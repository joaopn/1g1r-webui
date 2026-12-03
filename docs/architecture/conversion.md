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
| pack | ZArchive packs the title folder as `.wua`, adding files in sorted path order; the decrypted files are deleted |
| read back | ZArchive extracts the `.wua`; the folders and every file's size and SHA-1 must equal the decrypted ones; the folder checksum is read from this copy |
| list | the disc checksums, the folder checksum and the `.wua`'s size and SHA-1 go into the Wii U list |

The decryptor is the app's own Python (no external tool). Keys are never logged or shown. The run's free-space check counts the unzipped disc, the decrypted game, the `.wua` and the read-back together.

**One-way.** A `.wua` holds only the game's decrypted files: the disc's encryption, its other partitions and its layout are gone, so the disc cannot be rebuilt from it. The original zip is kept in `discarded/<label>/originals/` (unless the set deletes originals).

**The Wii U list.** igir cannot read `.wux` or `.wua`, and a `.wua`'s own bytes are in no DAT. When a conversion settles, it adds one row to the `wiiu_list` table: the disc's size, CRC32, MD5 and SHA-1, the folder checksum of the title folder, and the `.wua`'s size and SHA-1. The table belongs to the app, with no set and no path: renames, rescans, a restored conversion and a removed set leave it as it is. A disc converted again replaces its row.

**Folder checksum.** One SHA-1 over the game folder's files in sorted order of their relative path, each fed as its path (UTF-8), a NUL, its size in decimal, a NUL, then its bytes. Folders are not part of it. It depends only on the files, so a `.wua` another tool packed from the same game holds a folder with the same checksum.

**Identification.** A Wii U Scan skips igir. Each `.wua` is looked up in the list by its own size and SHA-1, then, if that finds nothing, by folder checksum: the `.wua` is unpacked once into a work folder beside it, the checksum of each folder at its root is read (a game, its update, its DLC; hidden folders are skipped), and the work folder is deleted. Both results are cached per file, so the next scan unpacks nothing. A `.wua` that cannot be unpacked is tried again by the next scan. The listed disc is matched against each DAT by SHA-1 and size (else CRC32 and size), and duplicates are compared by its SHA-1. A `.wua` not in the list is unmatched, with "not in the Wii U list (its disc was never converted here)", and is matched by hand.

**Same disc, same file.** ZArchive's packer adds a folder's files in the order the filesystem lists them. The image builds it with a small patch that adds them in sorted path order, so the same folder always packs to the same bytes, and a disc converted again gives the same `.wua`.

**Download.** `GET /api/wiiu/list.csv` (the Wii U row of Settings → Platform DATs) writes the list as CSV: `name,disc_size,disc_crc32,disc_md5,disc_sha1,folder_sha1,wua_size,wua_sha1`. The name is looked up at download time in the platform's active Redump DAT (several games joined with " / ", empty without a match or without the DAT). Named discs come first by name, then the rest; equal names by disc SHA-1.

## Runs

- A conversion runs a set's files on several workers ("Parallel conversions" in Advanced). Each worker takes one ROM through the whole pipeline. Only one set converts at a time: other sets wait their turn.
- There is no free-space check before a run. A conversion that fails with "no space left on device" stops the run, as Stop does: no new file starts, files in progress have their outputs deleted, and the run's message starts "stopped: the disk is full".
- Unpacked temporary data is deleted as soon as it is no longer needed.
- A run doesn't stop at the first failure (except a full disk). It goes through every file and lists the ones that failed.
- **Stop** (Home card or the run panel): finished files are kept, and files in progress have their outputs deleted.
- Originals go to `discarded/<label>/originals/`, and restoring one restores the whole conversion. A per-set option (off by default) deletes the originals instead.

## Decisions

**Conversion is one-way and comes first.** It is lossless and proven, so later steps (identification, 1G1R) only ever see one format. Converting versions that 1G1R later discards is accepted, because 1G1R comes later and can be undone.

**No keep-as-is formats.** If a file can be converted, it is. What can't be converted (a `.cdi`, which chdman can't read) is discarded, not kept.

In the user guide: [Conversion](../user-guide/conversion.md)
