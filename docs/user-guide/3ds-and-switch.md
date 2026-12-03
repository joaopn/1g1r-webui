---
title: "3DS, Switch and Wii U"
parent: User guide
nav_order: 7
---
# 3DS, Switch and Wii U

- 3DS: encrypted images are decrypted with your own console's keys (`boot9.bin`, `seeddb.bin`), added in the UI. No keys are included. A decrypted image is kept only if it matches the hashes its partitions carry; no DAT is needed.
- Switch: no public DAT exists, so files are identified by the title ID and version inside each file. 1G1R keeps every update and DLC; older updates can be discarded on the Updates & DLC tab, and updates and DLC can optionally be moved into a folder per game (`<Game>/update/`, `<Game>/dlc/`). With your own `prod.keys` (added in the UI, none included), versions are also read from files without a `cnmt.xml`. NSZ is converted to NSP; each NCA is checked against its content ID. XCI and XCZ (game card images) are not supported.

## Wii U

A Wii U set holds Redump's discs as they download: each disc a zipped `.wux` (or a bare `.wux`), its key in the set's `keys/` subfolder. The `keys/` folder is not listed or counted.

| File | |
|---|---|
| `<disc name>.zip` or `<disc name>.wux` | the disc |
| `keys/<disc name>.key` | its disc key, bare or zipped alone as `keys/<disc name>.zip` |
| `<disc name>.wua` | the target: Cemu's archive, one file per game, plays in Cemu without keys |

**Console keys** (Wii U set, Conversion tab). No keys are included.

| | |
|---|---|
| Wii U common key | needed; added once, as 16 bytes or 32 hex characters, and checked |
| Game keys: From the `keys/` subfolder | whether the set has `keys/`, how many disc keys it holds, and Export as keys.txt: one keys.txt made from them |
| Game keys: From an uploaded keys.txt | optional Upload, Cemu's list of disc keys: a disc without a key file in `keys/` uses the key that opens it |

**Convert** unzips the disc to a work folder, takes the whole disc's checksums (about a minute for a small disc, longer for bigger games), decrypts it with the disc key and the common key (every file is checked against the hashes the disc carries), packs it as `.wua`, then reads the `.wua` back and compares. While it works, the disc takes room for the unzipped disc, the decrypted game, the `.wua` and its read-back; each copy is deleted as soon as it is no longer needed. If the disk fills up, the run stops: finished discs are kept, and the disc in progress is cleaned up, its original untouched.

It is one-way: a `.wua` cannot be turned back into the disc. The original zip goes to `discarded/<set>/originals/` and is restored with one click (unless delete originals is on).

A disc without the common key or its disc key is flagged, with what is missing in its Becomes cell. Scan waits until it is converted or moved to `discarded/` from the same tab.

**Wii U list.** Each conversion adds a row to the app's Wii U list: the disc's size, CRC32, MD5 and SHA-1 (what Redump's DAT lists), the checksum of the game folder, and the `.wua`'s size and SHA-1. The list belongs to the app, not to a set: it stays when a set is removed. Converting the same disc again gives the same `.wua`.

**Scan** identifies each `.wua` through the list, against Redump's Wii U DAT: by the `.wua`'s own checksum, else by the checksum of the game folder it holds. A `.wua` made by Cemu or another tool is identified if this app converted the same disc before: it is unpacked once to read it, beside it, which needs free space for the game. Otherwise it stays unmatched ("not in the Wii U list (its disc was never converted here)") and can be matched by hand. 1G1R works as on other Redump platforms.

**Download WUA list** (Settings → Platform DATs, Wii U row) saves the list as a CSV file, one row per disc: the Redump name (from the Wii U Redump DAT at download time, empty without it), disc size, CRC32, MD5, SHA-1, folder checksum, `.wua` size and `.wua` SHA-1.

Not supported: updates and DLC, `.wud` and `.iso` images, split dumps (`game_part1.wud`), a `.wux` inside a 7z.

How it works: [Switch](../architecture/switch.md), [Conversion](../architecture/conversion.md)
