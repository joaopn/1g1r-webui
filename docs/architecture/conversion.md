---
title: Conversion
parent: Architecture
nav_order: 2
---
# Conversion

Every platform has one target format: zip, CHD, RVZ, NSP, WUA or the bare file. The README has the full table, and the target can be changed per platform in Romset management. Every file not in the target format is either converted or, if it can't be, moved to `discarded/`. Matching and 1G1R stay blocked until every file is in the target format, and nothing is checksummed before that.

```mermaid
flowchart LR
  F[File in the set] --> S{Status}
  S -- in target format --> DONE[Done]
  S -- convertible --> P[Proposed:<br/>a recipe]
  S -- "can't be converted<br/>(.cdi, broken archive,<br/>encrypted without keys)" --> FL[Flagged]
  P -->|Convert| R[Run: convert, prove,<br/>move original to<br/>discarded/label/originals/]
  R -- proven --> DONE
  R -- fails --> FAIL[Failed, original kept]
  FL -->|Move what can't be<br/>converted| D[discarded/label/manual/]
  FAIL -->|Move failed| D
```

## Recipes and their proof

A converted file is kept only if it is proven to hold the same data as the original. Otherwise the output is deleted and the original stays.

| Recipe | From → to | Proof |
|---|---|---|
| wrap | bare ROM → zip | the new zip is read again: its member's name, size and CRC32 equal the ROM's |
| unwrap | archived ROM → bare file (bare-file targets) | the extracted ROM's size and CRC32 equal what the scan listed |
| repack | 7z (or other archive) → zip | zip members checked one-to-one (name, size, CRC32) against a fresh listing |
| disc | cue/bin, gdi, iso, cso → CHD | `chdman verify`, then the tracks extracted again and compared with the originals |
| disc | iso, gcm → RVZ | `dolphin-tool verify` SHA1 equals the image's SHA1 |
| byteswap | N64 `.v64`/`.n64` → `.z64` | the output is read back and swapped again, and must equal the original (byte order comes from the file's magic bytes, not the extension) |
| decrypt | encrypted 3DS → decrypted `.3ds` | the image's own partition hashes (no DAT needed); needs the user's boot9/seeddb |
| nsp | NSZ → NSP | each NCA's hash equals its content ID |
| wiiu | Wii U `.wux` (bare or zipped) → `.wua` | every file matches the hashes the disc carries; the `.wua` extracted again gives the same folders and files (size, SHA-1). See [Wii U](#wii-u) |

Images already stripped of data (`.wbfs`, `.ciso`, NKit) are flagged and never converted further. CD tracks that aren't a whole number of sectors (patched translations) are padded with zeros so chdman keeps every byte, and the run reports a warning. If the padding isn't acceptable, the file can be removed.

## Wii U

| Step | |
|---|---|
| unzip | the `.wux` is extracted to a work folder; its size and CRC32 must equal the zip's listing |
| disc checksums | the whole disc, read as the uncompressed image: size, CRC32, MD5, SHA-1 (what Redump's DAT lists) |
| disc key | `keys/<disc name>.key` (bare or zipped alone), else the key of the uploaded `keys.txt` that opens the disc's partition table |
| decrypt | the game partition into Cemu's title folder (`code/`, `content/`, `meta/`); the ticket's title key is opened with the common key. Hashed contents are checked block by block up to the TMD, the others whole against the TMD's SHA-1. A mismatch fails the conversion. The unzipped `.wux` is deleted |
| pack | ZArchive packs the title folder as `.wua`; the decrypted files are deleted |
| read back | ZArchive extracts the `.wua`; the folders and every file's size and SHA-1 must equal the decrypted ones |

The decryptor is the app's own Python (no external tool). Keys are never logged or shown. The run's free-space check counts the unzipped disc, the decrypted game, the `.wua` and the read-back together.

**One-way.** A `.wua` holds only the game's decrypted files: the disc's encryption, its other partitions and its layout are gone, so the disc cannot be rebuilt from it. The original zip is kept in `discarded/<label>/originals/` (unless the set deletes originals).

**Identified by the disc's checksums.** igir cannot read `.wux` or `.wua`, and a `.wua`'s own bytes are in no DAT. When the conversion settles, the disc checksums are recorded for the `.wua` in the `disc_checksum` table. The row follows the file through renames, outlives rescans, and is dropped when the conversion is restored. A Wii U Scan skips igir and matches each DAT against the recorded SHA-1 and size (else CRC32 and size); duplicates are compared by the recorded SHA-1. A `.wua` without a record (made outside the app) is unmatched, with "no disc checksum recorded (converted outside the app)", and is matched by hand.

## Runs

- A conversion runs a set's files on several workers ("Parallel conversions" in Advanced). Each worker takes one ROM through the whole pipeline. Only one set converts at a time: other sets wait their turn, because each run checks free space for itself.
- Unpacked temporary data is deleted as soon as it is no longer needed.
- A run doesn't stop at the first failure. It goes through every file and lists the ones that failed.
- **Stop** (Home card or the run panel): finished files are kept, and files in progress have their outputs deleted.
- Originals go to `discarded/<label>/originals/`, and restoring one restores the whole conversion. A per-set option (off by default) deletes the originals instead.

## Decisions

**Conversion is one-way and comes first.** It is lossless and proven, so later steps (identification, 1G1R) only ever see one format. Converting versions that 1G1R later discards is accepted, because 1G1R comes later and can be undone.

**No keep-as-is formats.** If a file can be converted, it is. What can't be converted (a `.cdi`, which chdman can't read) is discarded, not kept.

In the user guide: [Conversion](../user-guide/conversion.md)
