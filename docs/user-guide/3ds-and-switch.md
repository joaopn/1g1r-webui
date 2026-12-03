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
| keys.txt | optional, Cemu's list of disc keys: a disc without a key file uses the key that opens it |
| Download keys.txt | a keys.txt made from the set's `keys/` files |

**Convert** unzips the disc to a work folder, takes the whole disc's checksums (about a minute for a small disc, longer for bigger games), decrypts it with the disc key and the common key (every file is checked against the hashes the disc carries), packs it as `.wua`, then reads the `.wua` back and compares. It needs free space for the unzipped disc, the decrypted game, the `.wua` and its read-back at once.

It is one-way: a `.wua` cannot be turned back into the disc. The original zip goes to `discarded/<set>/originals/` and is restored with one click (unless delete originals is on).

A disc without the common key or its disc key is flagged with what is missing. Scan waits until it is converted or moved to `discarded/` from the same tab.

**Scan** identifies each `.wua` by the disc checksums recorded at conversion, against Redump's Wii U DAT. 1G1R works as on other Redump platforms. A `.wua` made outside the app (in Cemu, for example) has no record: it stays unmatched ("no disc checksum recorded (converted outside the app)") and can be matched by hand.

Not supported: updates and DLC, `.wud` and `.iso` images, split dumps (`game_part1.wud`), a `.wux` inside a 7z.

How it works: [Switch](../architecture/switch.md), [Conversion](../architecture/conversion.md)
