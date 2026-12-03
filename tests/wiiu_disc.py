"""Small but complete Wii U discs for tests, encrypted with keys made up by the test: a disc
header, the partition table, an SI partition with the game's ticket, TMD and certificate,
and a GM partition whose file table spreads files over code/, content/ and meta/ in plain
and hashed contents, every hash right. `to_wux` stores the image as a WUX, zero and repeated
sectors kept once. Laid out from the same config fields `g1r.wiiu` reads."""

import hashlib
import os
import struct
from dataclasses import dataclass

from Cryptodome.Cipher import AES

from g1r.config import WiiUConfig

PRODUCT = b"WUP-P-TEST-00-101EUR-0"
TITLE_ID = 0x0005000010ABC000
VERSION = 32
SI_SECTOR = 4  # right after the partition table
GM_SECTOR = 16
DUPLICATE_SECTORS = 2  # two equal sectors after the game partition
TOTAL_SECTORS = 96
OFFSET_FACTOR = 0x20
SI_FOLDER_FILES = {"title.cert": 0, "title.tik": 0x20000, "title.tmd": 0x30000}
HASH_MODE_HASHED = 2
HASH = 20
FAN = 16

META_XML = (
    '<?xml version="1.0" encoding="utf-8"?>\n<menu type="complex" access="777">\n'
    f'  <title_version type="unsignedInt" length="4">{VERSION}</title_version>\n'
    f'  <title_id type="hexBinary" length="8">{TITLE_ID:016X}</title_id>\n</menu>\n'
).encode()


@dataclass(frozen=True)
class WiiUDisc:
    image: bytes
    disc_key: bytes
    common_key: bytes
    # What the game partition holds: file path -> bytes, and its folders.
    files: dict[str, bytes]
    dirs: set[str]
    title_id: str
    version: int
    # Disc offsets inside one file's data: in a plain content and in a hashed one.
    plain_at: int
    plain_file: str
    hashed_at: int
    hashed_file: str


def _cbc(key: bytes, iv: bytes, data: bytes) -> bytes:
    return AES.new(key, AES.MODE_CBC, iv).encrypt(data)


def _pad(data: bytes, unit: int) -> bytes:
    return data + bytes(-len(data) % unit)


def _layout(files: list[tuple[str, bytes]]) -> tuple[bytes, dict[str, int]]:
    """Files placed one after another (each at a multiple of the offset factor)."""
    payload, offsets = bytearray(), {}
    for path, data in files:
        payload += bytes(-len(payload) % OFFSET_FACTOR)
        offsets[path] = len(payload)
        payload += data
    return bytes(payload), offsets


def _fst(
    clusters: list[tuple[int, int]],
    files: dict[str, tuple[int, int, int]],
    dirs: set[str],
    c: WiiUConfig,
) -> bytes:
    """A file table: clusters (start sector, hash mode), files (cluster, offset, size)."""
    paths = sorted(set(files) | dirs)
    names = bytearray(b"\0")
    entries: list[bytes] = []

    def name_at(name: str) -> int:
        at = len(names)
        names.extend(name.encode() + b"\0")
        return at

    # Depth-first, each folder followed by what it holds.
    def walk(prefix: str, parent: int) -> None:
        children = sorted({p[len(prefix) :].split("/")[0] for p in paths if p.startswith(prefix)})
        for child in children:
            path = prefix + child
            if path in files:
                cluster, offset, size = files[path]
                word = name_at(child)
                entries.append(
                    struct.pack(c.fst_entry, word, offset // OFFSET_FACTOR, size, 0, cluster)
                )
            else:
                index = len(entries)
                entries.append(b"")
                word = (c.fst_dir_flag << c.fst_name_offset_bits) | name_at(child)
                walk(path + "/", index)
                entries[index] = struct.pack(c.fst_entry, word, parent, len(entries), 0, 0)

    entries.append(b"")
    walk("", 0)
    entries[0] = struct.pack(
        c.fst_entry, c.fst_dir_flag << c.fst_name_offset_bits, 0, len(entries), 0, 0
    )
    header = struct.pack(c.fst_header, bytes.fromhex(c.fst_magic), OFFSET_FACTOR, len(clusters))
    header = header.ljust(c.fst_header_bytes, b"\0")
    table = b"".join(struct.pack(">IIQIB11x", start, 0, 0, 0, mode) for start, mode in clusters)
    return header + table + b"".join(entries) + bytes(names)


def _hashed(payload: bytes, key: bytes, c: WiiUConfig) -> tuple[bytes, bytes]:
    """A hashed content (encrypted) and its H3 hashes."""
    data_bytes = c.hashed_block_bytes - c.hash_area_bytes
    blocks = [
        payload[i : i + data_bytes].ljust(data_bytes, b"\0")
        for i in range(0, max(len(payload), 1), data_bytes)
    ]
    h0 = [hashlib.sha1(b).digest() for b in blocks]

    def groups(hashes: list[bytes]) -> list[bytes]:
        return [
            b"".join(hashes[i : i + FAN]).ljust(FAN * HASH, b"\0")
            for i in range(0, len(hashes), FAN)
        ]

    h0_groups = groups(h0)
    h1 = [hashlib.sha1(g).digest() for g in h0_groups]
    h1_groups = groups(h1)
    h2 = [hashlib.sha1(g).digest() for g in h1_groups]
    h2_groups = groups(h2)
    h3 = b"".join(hashlib.sha1(g).digest() for g in h2_groups)
    out = bytearray()
    for number, block in enumerate(blocks):
        area = (
            h0_groups[number // FAN] + h1_groups[number // FAN**2] + h2_groups[number // FAN**3]
        ).ljust(c.hash_area_bytes, b"\0")
        out += _cbc(key, bytes(c.aes_block_bytes), area)
        out += _cbc(key, h0[number][: c.aes_block_bytes], block)
    return bytes(out), h3


def build(config: WiiUConfig, common_key: bytes | None = None) -> WiiUDisc:
    """A disc with random keys (`common_key`: that one instead, so several discs share it)."""
    c = config
    disc_key, title_key = os.urandom(16), os.urandom(16)
    common_key = common_key or os.urandom(16)
    sector = c.sector_bytes
    rpx = os.urandom(70000)
    big = os.urandom(18 * (c.hashed_block_bytes - c.hash_area_bytes) + 1234)
    contents_files = [
        [("code/app.xml", b"<app/>\n" * 9), ("code/cos.xml", b"<cos/>\n" * 5)],
        [("code/game.rpx", rpx)],
        [("content/big.bin", big), ("content/sub/a.txt", b"hello\n"), ("content/empty.dat", b"")],
        [("meta/meta.xml", META_XML), ("meta/iconTex.tga", os.urandom(5000))],
    ]
    hashed = [False, False, True, True]
    dirs = {"code", "content", "content/sub", "content/nothing", "meta"}
    # The game partition: header, file table (content 0), then the contents.
    contents, files, h3s = [], {}, []
    next_sector = 2
    clusters = [(0, 0)]
    for index, (members, is_hashed) in enumerate(zip(contents_files, hashed, strict=True), 1):
        payload, offsets = _layout(members)
        if is_hashed:
            data, h3 = _hashed(payload, title_key, c)
            size, digest = len(data), hashlib.sha1(h3).digest()
        else:
            size = len(_pad(payload, sector))
            plain = payload.ljust(size, b"\0")
            iv = index.to_bytes(2, "big").ljust(16, b"\0")
            data, h3, digest = _cbc(title_key, iv, plain), b"", hashlib.sha1(plain).digest()
        contents.append((index, is_hashed, size, digest, next_sector, data, offsets))
        h3s.append(h3)
        for path, body in members:
            files[path] = (index, offsets[path], len(body))
        clusters.append((next_sector, HASH_MODE_HASHED if is_hashed else 1))
        next_sector += -(-size // sector)
    fst = _fst(clusters, files, dirs, c)
    fst_size = len(_pad(fst, sector))
    fst_plain = fst.ljust(fst_size, b"\0")
    fst_record = (0, False, fst_size, hashlib.sha1(fst_plain).digest())
    # TMD and ticket.
    records = [fst_record] + [(i, h, s, d) for i, h, s, d, *_ in contents]
    tmd = bytearray(c.tmd_contents_offset + len(records) * c.tmd_content_bytes)
    struct.pack_into(c.tmd_title_id, tmd, c.tmd_title_id_offset, TITLE_ID)
    struct.pack_into(c.tmd_version_count, tmd, c.tmd_version_offset, VERSION, len(records))
    for number, (index, is_hashed, size, digest) in enumerate(records):
        kind = 0x2000 | 1 | (c.hashed_flag if is_hashed else 0)
        struct.pack_into(
            c.tmd_content,
            tmd,
            c.tmd_contents_offset + number * c.tmd_content_bytes,
            index,
            index,
            kind,
            size,
            digest,
        )
    ticket = bytearray(0x350)
    title_id = TITLE_ID.to_bytes(8, "big")
    ticket[c.ticket_title_id_offset : c.ticket_title_id_offset + 8] = title_id
    ticket[c.ticket_key_offset : c.ticket_key_offset + 16] = _cbc(
        common_key, title_id.ljust(16, b"\0"), title_key
    )
    image = bytearray(TOTAL_SECTORS * sector)
    image[: len(PRODUCT)] = PRODUCT
    # GM header with the H3 table: where the hashes start, then one start per content.
    h3_offsets, hash_area = [], b""
    entries = len(records) + 1
    for h3 in [b""] + h3s:
        h3_offsets.append(entries * 4 + len(hash_area))
        hash_area += h3
    h3_table = struct.pack(f">{entries}I", entries * 4, *h3_offsets) + hash_area
    gm = GM_SECTOR * sector
    struct.pack_into(
        c.partition_header,
        image,
        gm,
        bytes.fromhex(c.partition_magic),
        sector,
        len(h3_table),
        entries,
        len(fst),
        1,
    )
    image[gm + c.h3_table_offset : gm + c.h3_table_offset + len(h3_table)] = h3_table
    image[gm + sector : gm + sector + fst_size] = _cbc(title_key, bytes(16), fst_plain)
    for _, _, _, _, start, data, _ in contents:
        image[gm + start * sector : gm + start * sector + len(data)] = data
    # SI: header, file table, then cluster 2 with the folder of the game partition (index 1).
    si = SI_SECTOR * sector
    si_members = {
        "title.cert": os.urandom(0xA00),
        "title.tik": bytes(ticket),
        "title.tmd": bytes(tmd),
    }
    folder = format(1, c.si_folder_format)
    si_files = {
        f"{folder}/{name}": (2, SI_FOLDER_FILES[name], len(body))
        for name, body in si_members.items()
    }
    si_fst = _fst([(0, 0), (0, 0), (2, 0)], si_files, {folder}, c)
    struct.pack_into(
        c.partition_header,
        image,
        si,
        bytes.fromhex(c.partition_magic),
        sector,
        0,
        0,
        len(si_fst),
        1,
    )
    image[si + sector : si + sector + len(_pad(si_fst, 16))] = _cbc(
        disc_key, bytes(16), _pad(si_fst, 16)
    )
    cluster = bytearray(max(SI_FOLDER_FILES.values()) + len(tmd))
    for name, body in si_members.items():
        cluster[SI_FOLDER_FILES[name] : SI_FOLDER_FILES[name] + len(body)] = body
    cluster = _pad(bytes(cluster), c.raw_chunk_bytes)
    for number in range(len(cluster) // c.raw_chunk_bytes):
        chunk = cluster[number * c.raw_chunk_bytes : (number + 1) * c.raw_chunk_bytes]
        at = si + 2 * sector + number * c.raw_chunk_bytes
        image[at : at + len(chunk)] = _cbc(disc_key, number.to_bytes(16, "big"), chunk)
    assert si + 2 * sector + len(cluster) <= gm
    # Partition table.
    table = bytearray(c.partition_table_bytes)
    struct.pack_into(c.partition_table_header, table, 0, bytes.fromhex(c.partition_table_magic), 2)
    gm_name = f"GM{TITLE_ID:016X}".ljust(30, "0").encode()
    for number, (name, start) in enumerate(((b"SI", SI_SECTOR), (gm_name, GM_SECTOR))):
        at = c.partition_entries_offset + number * c.partition_entry_bytes
        struct.pack_into(c.partition_entry, table, at, name, start)
        table[at + 31] = 1
    at = c.partition_table_offset
    image[at : at + len(table)] = _cbc(disc_key, bytes(16), bytes(table))
    # Two equal sectors after the game partition; zeros up to the end.
    end = GM_SECTOR + next_sector
    assert end + DUPLICATE_SECTORS < TOTAL_SECTORS
    for number in range(DUPLICATE_SECTORS):
        image[(end + number) * sector : (end + number + 1) * sector] = b"\xa5" * sector

    def disc_offset(index: int, path: str) -> int:
        start, offsets = contents[index - 1][4], contents[index - 1][6]
        position = offsets[path] + 100
        if hashed[index - 1]:
            data_bytes = c.hashed_block_bytes - c.hash_area_bytes
            block, within = divmod(position, data_bytes)
            position = block * c.hashed_block_bytes + c.hash_area_bytes + within
        return gm + start * sector + position

    return WiiUDisc(
        image=bytes(image),
        disc_key=disc_key,
        common_key=common_key,
        files={path: body for members in contents_files for path, body in members},
        dirs=dirs,
        title_id=f"{TITLE_ID:016x}",
        version=VERSION,
        plain_at=disc_offset(2, "code/game.rpx"),
        plain_file="code/game.rpx",
        hashed_at=disc_offset(3, "content/big.bin") + 5 * c.hashed_block_bytes,
        hashed_file="content/big.bin",
    )


def to_wux(image: bytes, config: WiiUConfig) -> bytes:
    """The image as a WUX: each distinct sector stored once, in order of first use."""
    sector = config.sector_bytes
    stored: dict[bytes, int] = {}
    index = []
    for at in range(0, len(image), sector):
        data = image[at : at + sector].ljust(sector, b"\0")
        index.append(stored.setdefault(data, len(stored)))
    header = struct.pack(
        config.wux_header, config.wux_magic.encode(), config.wux_magic2, sector, len(image), 0
    )
    table = b"".join(struct.pack(config.wux_index_entry, i) for i in index)
    head = _pad(header + table, sector)
    return head + b"".join(stored)
