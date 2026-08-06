# SD Card, USB & Hard Drive Recovery Toolkit

A set of read-only Python scripts for recovering **documents, photos and
video** from a damaged or reformatted SD card, USB stick or hard drive,
written for macOS but usable on Linux.

Built while trying to recover footage from a DJI Osmo Pocket card whose
`/DCIM` folder had vanished, so the video tooling is the deepest part. The
filesystem and carving tools are format-agnostic and work just as well on
photographs. Each tool exists because the previous one hit a wall, so they're
best understood as a sequence of increasingly stubborn approaches rather than
a single program.

**Everything here only ever reads from the card. Nothing writes to it.**

> **Before you start:** stop using the card. Every write reduces what can
> be recovered. Never save recovered files back onto the card you're
> recovering from — write them to your computer's own drive.

---

## Setup — read this first

Almost every problem people hit with these scripts is one of two things:
running them from the wrong folder, or running an old copy. Both are avoided
by following this section once.

### 1. Get the files

```bash
cd ~
git clone https://github.com/desmondmanoj21-cmd/sd-recovery.git
```

That creates a folder called `sd-recovery` in your home directory with every
script inside it.

If you'd rather not use git, use **Code → Download ZIP** on the GitHub page,
then unzip it and move the resulting folder to your home directory.

### 2. Go into the folder before running anything

**This is the step that trips everyone up.** Every command in this README
assumes your terminal is already inside the toolkit folder. Opening a fresh
Terminal window puts you in your home directory, *not* in the toolkit, so the
scripts won't be found:

```
python3: can't open file '/Users/you/fs_identify.py': [Errno 2] No such file or directory
```

That error means only one thing: you're in the wrong folder. Fix it with:

```bash
cd ~/sd-recovery
```

You have to do this **every time you open a new Terminal window.** To check
where you are at any point, run `pwd`. To confirm the scripts are there, run
`ls` — you should see `fs_identify.py`, `device_select.py` and the rest.

### 3. Keep exactly one copy

Keep all the scripts together in one folder. They share `device_select.py`,
which is what finds your card. A script separated from it still runs, but
you'll have to name the device yourself every time.

Just as important: **don't keep old copies of the toolkit lying around.** If
you have two folders with these scripts in them, you will eventually run the
wrong one and get behaviour that doesn't match these docs. If you end up with
a spare, rename it so it can't be confused:

```bash
mv ~/sd-recovery-old ~/ARCHIVE-do-not-use-sd-recovery-old
```

To confirm the copy you're running is current, check that `fs_identify.py`
lists four usage lines including `--list-devices`:

```bash
head -20 fs_identify.py
```

If it only shows one usage line, you're on an old copy — pull the latest with
`git pull`, or re-download.

### 4. Requirements

Python 3.8 or newer. No third-party packages, no Xcode, nothing to compile.
On macOS, Python 3 is already installed.

Reading a raw disk device needs root, so the device-reading tools run under
`sudo`. The tools that only touch files already on your computer
(`mp4_repair.py`, `validate_mp4.py`, `mp4_frames.py`, `inspect_media.py`) do
not need `sudo`.

---

## Two ways to recover, and which one you need

**Filesystem-aware** (`exfat_recover.py`) reads the drive's own records, so it
returns **original filenames, folders, dates**, and can follow a file that was
split into pieces. It reads **exFAT only** — the standard format for SD cards
over 32 GB and most large USB sticks.

**Carving** (`carve.py`) ignores the filesystem completely and finds files by
their own signatures. It therefore works on **any drive** — NTFS, APFS, ext4,
a reformatted partition, or a filesystem too damaged to mount — which makes it
the tool for hard drives. The trade-off is real: filenames, folders and dates
live in the filesystem, not in the files, so everything comes back numbered.

Run `fs_identify.py` first. If it says exFAT, start with `exfat_recover.py`.
Anything else, go straight to `carve.py`.

## Quick start

```bash
cd ~/sd-recovery          # every session starts here
sudo python3 fs_identify.py
```

Pick your card from the list. That tells you what you're actually dealing
with, and the rest follows from there.

## Finding your card

**You don't have to work out which disk is which.** Run any tool without
naming a device and it will show you what's attached and let you pick:

```bash
sudo python3 fs_identify.py
```

```
==============================================================================
ATTACHED PARTITIONS
==============================================================================
  Pick by number. Match your card by SIZE and FORMAT together —
  a camera card is exFAT or FAT32 and its size matches the label.

     1.  disk3s1        500.0 MB  partition   MS-DOS FAT32   internal
  !  2.  disk3s2        459.9 GB  partition   APFS           internal  mounted at / — SYSTEM DISK
  *  3.  disk6s1        119.1 GB  partition   ExFAT          external  Untitled

  * = looks like a removable camera card
  ! = the disk this computer booted from. Do not pick this one
      unless you are certain you are recovering from it.

  Device number [3], or q to quit:
```

To just see the list without running anything:

```bash
python3 device_select.py
# or, from any tool:
python3 fs_identify.py --list-devices
```

### Naming a device directly

> **The `6` in every example below is just an example.** Device numbers are
> handed out in the order things are attached, so yours will almost certainly
> be different — and the same card can come back as a different number after
> a reboot or a replug. Don't copy `disk6` from these docs; run a tool with
> no device, or `--list-devices`, to see what yours actually is.

If you already know which one it is, all of these work and mean the same
thing (substituting your own number):

| You type | Meaning |
| --- | --- |
| `/dev/rdisk6s1` | full path to the raw device |
| `/dev/disk6s1` | buffered path — converted to raw automatically on macOS |
| `disk6s1` | bare identifier |
| `6s1` | disk number and partition |
| `6` | just the number; the partition is chosen for you |

On Linux the names look different again — `/dev/sdb1`, or `/dev/mmcblk0p1`
for a built-in card reader. Full paths work there the same way; the numeric
shorthands are macOS-shaped and won't match.

A disk image file also works, which is useful for testing without
touching the card:

```bash
sudo python3 exfat_recover.py ~/card.img ~/Downloads/recovered
```

### The safety rule

The disk your computer booted from is **refused by default**. Scanning it
is almost never what you want, and it's the classic way to spend hours
reading the wrong drive. If you really are recovering from your internal
disk, pass `--allow-system-disk` to say so deliberately.

Mounted volumes produce a warning rather than a refusal — reading one can
give inconsistent results, so unmount first while leaving the card plugged
in:

```bash
diskutil unmountDisk /dev/disk6      # macOS
sudo umount /dev/sdb1                # Linux
```

### Whole disk or partition?

- `diskN` — the whole card, including space outside any partition
- `diskNs1` — just the partition holding the filesystem

Each tool knows which one it wants and will switch for you if you name the
other, so this rarely matters now. `fs_deepscan.py` is the one that
genuinely needs the whole disk, because it looks for filesystems in space
that no longer belongs to any partition.

On macOS the tools prefer the **raw** device (`/dev/rdiskN`, note the
leading `r`) automatically — it's substantially faster for the sequential
reads these tools do.

## The tools

### Choosing what to work on

| Script | What it does |
| --- | --- |
| `device_select.py` | Shared by every tool that touches a device. Asks the operating system what's attached, shows a menu, accepts shorthand, and refuses the boot disk unless told otherwise. Run it directly to list devices. |

### Working out what's there

| Script | What it does |
| --- | --- |
| `fs_identify.py` | Reads the boot records and reports what format a device really is. Partition type bytes lie — `0x07` means both NTFS and exFAT — so this checks the actual filesystem, including backup boot sectors when the primary is damaged. |
| `fs_deepscan.py` | Scans every sector for filesystem boot records, including space outside any partition. Finds filesystems left behind by a reformat, then mounts and reads them. Comparable to TestDisk's deeper search, but it validates geometry before reporting, so it doesn't produce pages of false positives. |

### Getting files out

| Script | What it does |
| --- | --- |
| `carve.py` | Recovers by signature from **any** drive, whatever the filesystem — the tool for hard drives, NTFS, APFS, and reformatted partitions. Handles PDF, Word, Excel, PowerPoint (modern and legacy), JPEG, PNG, GIF, HEIC, MP4 and AVI. Measures each file by walking its own structure, so nothing comes out truncated or padded. Resumable, since a large drive takes hours. |
| `exfat_recover.py` | The main tool, for photos and video alike. Walks the exFAT directory tree, sweeps the whole card for orphaned directory entries, and carves raw JPEG, PNG and MP4 data when no directory record survives at all. Recovers original filenames and cluster maps where directory records do survive. |
| `mp4_reconstruct.py` | Works backwards from each surviving MP4 index to calculate where its file began, then checks whether a real file header sits at that position. Also reports what every index describes — duration, resolution, codec, recording date — even for footage that's gone. |
| `mp4_forge.py` | For files whose header is destroyed. An index states where its frames began and how many bytes they occupy, so a replacement header of exactly the right size can be synthesised, leaving every offset still pointing at the correct bytes. Grades each result HIGH / MEDIUM / LOW / EMPTY. |

### Fixing what you got

| Script | What it does |
| --- | --- |
| `mp4_repair.py` | For a file whose index is present but unreachable because the box chain is broken. Finds the index by scanning, then rebuilds a valid structure around it. Runs on files already on disk, so it takes seconds. |
| `validate_mp4.py` | Checks whether a recovered file's index points at data actually inside the file. Tells you which files are worth opening rather than making you try dozens. |
| `mp4_frames.py` | Walks the frame chain to find the first byte of wrong data, and reports whether that point sits on a cluster boundary — the signature of a fragmented recording. |
| `inspect_media.py` | Identifies what a single file really is. Useful for camera-specific formats: DJI's `.SCR` files look like video but are single JPEG stills. |

## A typical run

Every line assumes you have already run `cd ~/sd-recovery`. None of these
name a device, so each one starts by asking which card to use. Add
`/dev/rdisk6s1` (or just `6s1`) to any of them to skip the prompt.

```bash
# 1. What is this thing?
sudo python3 fs_identify.py

# 2. What's still listed in the directory tree?
sudo python3 exfat_recover.py --list --all --min-size=0

# 3. Sweep the whole card for deleted directory records
sudo python3 exfat_recover.py --list --scan --all --min-size=0

# 4. If that finds files, extract them
sudo python3 exfat_recover.py ~/Downloads/recovered --scan --all

# 5. If the directory is gone entirely, work from the video indexes
sudo python3 mp4_reconstruct.py --rebuild ~/Downloads/rebuilt
sudo python3 mp4_forge.py --build ~/Downloads/forged

# 6. Sort out what you actually got
python3 mp4_repair.py ~/Downloads/rebuilt
python3 validate_mp4.py ~/Downloads/rebuilt/repaired
python3 mp4_frames.py ~/Downloads/rebuilt/repaired
```

Recovered folders are created by `sudo`, so take ownership before opening
them:

```bash
sudo chown -R $(whoami) ~/Downloads/recovered
```

## Recovering from a hard drive

Hard drives are not exFAT, so the filesystem tools won't read them. Carve
instead:

```bash
sudo python3 carve.py                              # pick the drive
sudo python3 carve.py /dev/disk4 ~/recovered       # or name it
sudo python3 carve.py 4 ~/recovered --only=documents
```

Three things worth knowing before you start:

- **It takes hours.** Every byte gets read. A 4 TB drive at 150 MB/s is
  roughly eight hours. Ctrl-C is safe and `--resume` picks up where it
  stopped.
- **Leave room for the output.** Carving can return more than you expect,
  including files you deleted years ago. Write to a *different* drive with
  plenty of space — never onto the drive you're recovering.
- **SSDs are often unrecoverable.** When you delete a file on an SSD, TRIM
  usually tells the drive to discard those blocks for real, within minutes.
  If that has happened the data is physically gone and no tool can retrieve
  it. Mechanical drives don't do this, which is why they recover far better.

## Useful flags

Available on every tool that reads a device:

- `--list-devices` — show what's attached and exit
- `--allow-system-disk` — permit reading the disk the computer booted from

`exfat_recover.py`:

- `--list` — report only, extract nothing
- `--scan` — sweep the whole card for orphaned directory entries
- `--carve` — ignore the filesystem, hunt for raw video and photos
- `--carve-video` / `--carve-images` — carve only one or the other
- `--all` — every file type, not just media
- `--deleted-only` — only entries marked deleted
- `--min-size=N` — skip files under N megabytes (default 0, keep
  everything). Raising this cuts noise when hunting video; leave it alone
  for photographs, which are usually well under a megabyte

`fs_deepscan.py`:

- `--mount=N` — read the filesystem at byte offset N
- `--extract DIR` — pull its files out
- `--all` — include non-media files

`mp4_forge.py`:

- `--build DIR` — write the reconstructed files out
- `--min-confidence=high|medium|low` — how much corroboration to require

`mp4_frames.py`:

- `--cluster-size=N` — cluster size to test boundaries against (default
  131072, typical for a 128 GB exFAT card). `fs_identify.py` reports the
  real figure for your card.

## Troubleshooting

**`can't open file ... No such file or directory`**
You're not in the toolkit folder. Run `cd ~/sd-recovery` and try again. This
happens every time you open a new Terminal window.

**`sudo python3 fs_identify.py` asks for a device instead of showing a menu**
`device_select.py` isn't sitting next to the script, or you're running an old
copy. Run `ls` to check both files are in the same folder, and `head -20
fs_identify.py` to confirm the version.

**`command not found: git` or `command not found: gh`**
`git` comes with Apple's Command Line Tools; macOS will offer to install them
the first time you run it. `gh` is a separate optional tool and isn't needed —
use `git clone` or Download ZIP instead.

**A URL pasted into Terminal gives `no such file or directory`**
A URL on its own isn't a command. It needs `git clone` in front of it.

**Permission denied reading the device**
The device-reading tools need `sudo`. The file-only tools don't.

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

**Disk numbers move.** `/dev/disk6s1` is not a name that belongs to your
card. It's a slot number macOS assigns in attachment order, so it depends on
what else is plugged in and changes between reboots and reinsertions. On
another machine the same card could be `disk2`. That's why the tools ask the
operating system rather than trusting a number written down last week — and
why you should never copy a device path out of documentation.

## Status

Written and tested against synthetic disk images covering each failure
mode, plus one real damaged 128 GB card. That's a narrow basis. Expect
rough edges on other cameras, filesystems and damage patterns.

Device enumeration is tested on macOS and Linux. Windows is not supported.

Contributions and bug reports welcome, especially test cases from cards
these tools handle badly.
