"""Wii U discs in WUX form: the disc read back whole, and its game partition decrypted.

A WUX keeps each distinct disc sector once, with a table naming the stored sector of every
disc sector. `WuxReader` gives the disc's bytes from any seekable file object (a .wux file,
or a .wux member of a zip opened with `ZipFile.open`); stored sectors used more than once are
kept in memory (up to `wiiu.sector_cache_bytes`) so a zip member is not read backwards for
them. `disc_digests` hashes the disc as the uncompressed image, sector by sector.
`read_tree` gives a game folder's folder checksum, which identifies a .wua through the Wii U
list whichever tool packed it.

`decrypt_game` writes the game (GM) partition's files the way Cemu reads a title folder
(code/, content/, meta/). The disc key opens the partition table and the system (SI)
partition, which holds the game partition's ticket and TMD; the ticket's title key,
decrypted with the Wii U common key, opens the game partition. Every content is checked
against the hashes the disc carries (hashed contents block by block up to the TMD, the
others whole against the TMD), so a damaged dump fails instead of writing wrong files.
Layout as Cemu (FST.cpp) and JNUSLib read it. The keys come from the user: none is logged or
put in a message.
"""

import hashlib
import shutil
import struct
import subprocess
import zlib
from array import array
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from Cryptodome.Cipher import AES

from g1r import stopping
from g1r.config import WiiUConfig, ZArchiveConfig

# (bytes done, bytes in all)
Progress = Callable[[int, int], None]
# array typecode of the sector table (unsigned 32-bit).
INDEX_TYPE = "I"
BAD_DUMP = "the disc is likely a bad dump"
WRONG_DISC_KEY = "the disc key is wrong: it does not open this disc"
WRONG_COMMON_KEY = "the Wii U common key is wrong: the game's file table does not decrypt"
DAMAGED_FST = f"the game's file table is damaged: {BAD_DUMP}"
HASH_SIZE = hashlib.sha1().digest_size
# The folder checksum's fields: a path in UTF-8 (a name that is not, as its bytes), a size,
# each ending in a NUL byte.
PATH_ENCODING = "utf-8"
PATH_ERRORS = "surrogateescape"
FIELD_END = b"\0"
# The scan's file cache step holding a .wua's own SHA-1; a conversion stores it for its output.
WUA_SHA1_STEP = "wua-sha1"


class WiiUError(Exception):
    """The disc cannot be read or decrypted; the message is shown to the user."""


class _Mismatch(Exception):
    """A content does not match its hash at payload `position` (None: the whole content)."""

    def __init__(self, position: int | None = None, size: int = 0):
        super().__init__()
        self.position = position
        self.size = size


@dataclass(frozen=True)
class DiscDigests:
    size: int
    crc32: str
    md5: str
    sha1: str


@dataclass(frozen=True)
class TitleInfo:
    # 16 lowercase hex digits; Cemu names a title folder "<title_id>_v<version>".
    title_id: str
    version: int


@dataclass(frozen=True)
class _Partition:
    index: int
    name: str
    start: int


@dataclass(frozen=True)
class _File:
    path: str
    cluster: int
    offset: int
    size: int


@dataclass(frozen=True)
class _Fst:
    clusters: list[int]
    dirs: list[str]
    files: list[_File]


@dataclass(frozen=True)
class _Content:
    content_id: int
    index: int
    hashed: bool
    size: int
    sha1: bytes


def _read_exact(handle: BinaryIO, size: int) -> bytes:
    """Up to `size` bytes (a stream may return fewer per read)."""
    parts, left = [], size
    while left > 0 and (part := handle.read(left)):
        parts.append(part)
        left -= len(part)
    return b"".join(parts)


class WuxReader:
    """The disc inside a WUX, read through `handle` (seekable; kept open by the caller)."""

    def __init__(self, handle: BinaryIO, config: WiiUConfig):
        self.config = config
        self._handle = handle
        header_bytes = struct.calcsize(config.wux_header)
        handle.seek(0)
        head = _read_exact(handle, header_bytes)
        if len(head) != header_bytes:
            raise WiiUError("not a WUX disc image")
        magic, magic2, sector, size, _ = struct.unpack(config.wux_header, head)
        if magic != config.wux_magic.encode() or magic2 != config.wux_magic2 or sector <= 0:
            raise WiiUError("not a WUX disc image")
        count = -(-size // sector)
        entry = struct.calcsize(config.wux_index_entry)
        table = _read_exact(handle, count * entry)
        if len(table) != count * entry:
            raise WiiUError(f"the WUX image is cut short: {BAD_DUMP}")
        self._index = array(
            INDEX_TYPE, (value for (value,) in struct.iter_unpack(config.wux_index_entry, table))
        )
        self._data_start = -(-(header_bytes + len(table)) // sector) * sector
        self.sector_bytes = sector
        self.size = size
        self.sectors = count
        self._shared = {stored for stored, uses in Counter(self._index).items() if uses > 1}
        self._cache: dict[int, bytes] = {}
        self._cache_limit = config.sector_cache_bytes // sector

    def sector(self, number: int) -> bytes:
        """Disc sector `number` (always a full sector)."""
        stored = self._index[number]
        data = self._cache.get(stored)
        if data is not None:
            return data
        self._handle.seek(self._data_start + stored * self.sector_bytes)
        data = _read_exact(self._handle, self.sector_bytes)
        if len(data) != self.sector_bytes:
            raise WiiUError(f"the WUX image is cut short: {BAD_DUMP}")
        if stored in self._shared and len(self._cache) < self._cache_limit:
            self._cache[stored] = data
        return data

    def read(self, offset: int, size: int) -> bytes:
        if offset < 0 or size < 0 or offset + size > self.size:
            raise WiiUError(f"the disc's data runs past its end: {BAD_DUMP}")
        out = bytearray()
        while size > 0:
            number, within = divmod(offset, self.sector_bytes)
            take = min(size, self.sector_bytes - within)
            out += memoryview(self.sector(number))[within : within + take]
            offset += take
            size -= take
        return bytes(out)


def disc_digests(reader: WuxReader, progress: Progress | None = None) -> DiscDigests:
    """CRC32, MD5 and SHA-1 of the whole disc, as the uncompressed image has it."""
    md5, sha1, crc = hashlib.md5(), hashlib.sha1(), 0
    batch = bytearray()
    done = 0
    for number in range(reader.sectors):
        batch += reader.sector(number)
        last = number == reader.sectors - 1
        if len(batch) >= reader.config.digest_chunk_bytes or last:
            if last:
                del batch[reader.size - done :]
            md5.update(batch)
            sha1.update(batch)
            crc = zlib.crc32(batch, crc)
            done += len(batch)
            batch.clear()
            if progress is not None:
                progress(done, reader.size)
    return DiscDigests(
        reader.size, format(crc, reader.config.crc_format), md5.hexdigest(), sha1.hexdigest()
    )


@dataclass(frozen=True)
class ListEntry:
    """A row of the Wii U list: the disc a .wua was made from, the folder checksum of its
    game folder (`read_tree`), and the .wua's own size and SHA-1."""

    disc: DiscDigests
    folder_sha1: str
    wua_size: int
    wua_sha1: str


@dataclass(frozen=True)
class Tree:
    """A folder read once: the folders under it and each file's size and SHA-1 (SHA-1 ""
    when not asked for), by POSIX path relative to it, and its folder checksum."""

    folders: frozenset[str]
    files: dict[str, tuple[int, str]]
    checksum: str


def read_tree(
    folder: Path, chunk_bytes: int, check: Callable[[], None], per_file: bool = True
) -> Tree:
    """`folder`'s files and its folder checksum, from one read of each file.

    The folder checksum is one SHA-1 over the folder's regular files in sorted order of
    their POSIX path relative to `folder` (Python str order), each fed as its path in
    UTF-8, a NUL byte, its size in decimal ASCII, a NUL byte, then its bytes. Folders (empty
    ones too) are not part of it. A link, or anything else that is neither a file nor a
    folder, is refused. `check` runs between chunks (a stop raises there); `per_file`: also
    each file's own SHA-1."""
    entries = {}
    for path in folder.rglob("*"):
        check()
        entries[path.relative_to(folder).as_posix()] = path
    folders, files = set(), {}
    whole = hashlib.sha1(usedforsecurity=False)
    for name in sorted(entries):
        path = entries[name]
        if path.is_symlink():
            raise WiiUError(f"{name} is a link")
        if path.is_dir():
            folders.add(name)
            continue
        if not path.is_file():
            raise WiiUError(f"{name} is not a file")
        size = path.stat().st_size
        whole.update(name.encode(PATH_ENCODING, PATH_ERRORS) + FIELD_END)
        whole.update(str(size).encode("ascii") + FIELD_END)
        own = hashlib.sha1(usedforsecurity=False)
        with path.open("rb") as handle:
            while chunk := handle.read(chunk_bytes):
                check()
                whole.update(chunk)
                if per_file:
                    own.update(chunk)
        files[name] = (size, own.hexdigest() if per_file else "")
    return Tree(frozenset(folders), files, whole.hexdigest())


def file_sha1(path: Path, chunk_bytes: int, check: Callable[[], None]) -> str:
    """The SHA-1 of a file (a .wua's own checksum), `check` between chunks."""
    digest = hashlib.sha1(usedforsecurity=False)
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_bytes):
            check()
            digest.update(chunk)
    return digest.hexdigest()


class ZArchiveError(WiiUError):
    """ZArchive failed; the message says how."""


def run_zarchive(config: ZArchiveConfig, source: Path, output: Path, size: int) -> None:
    """`zarchive <source> <output>`: packs a folder into a new file (it refuses an existing
    one), or extracts a file into a folder. Its time limit grows with `size` (bytes). Run
    through `stopping.run`, so a stopped conversion kills it."""
    timeout = min(
        config.timeout_seconds + size / config.min_bytes_per_second,
        config.max_timeout_seconds,
    )
    try:
        result = stopping.run(
            [config.binary, str(source), str(output)],
            timeout,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ZArchiveError(str(exc)) from exc
    if result.returncode != 0:
        detail = (result.stdout or "").strip().splitlines()
        raise ZArchiveError(detail[-1] if detail else f"it exited with {result.returncode}")


def _cipher(key: bytes, iv: bytes):
    return AES.new(key, AES.MODE_CBC, iv)


def _raw_table(reader: WuxReader) -> bytes:
    c = reader.config
    return reader.read(c.partition_table_offset, c.partition_table_bytes)


def _opened_table(raw: bytes, disc_key: bytes, c: WiiUConfig) -> bytes | None:
    """The partition table decrypted with `disc_key`, or None when the key does not open it."""
    if len(disc_key) != c.key_bytes:
        return None
    table = _cipher(disc_key, bytes(c.aes_block_bytes)).decrypt(raw)
    return table if table.startswith(bytes.fromhex(c.partition_table_magic)) else None


def _partition_table(reader: WuxReader, disc_key: bytes) -> bytes | None:
    """The decrypted partition table, or None when the key does not open it."""
    return _opened_table(_raw_table(reader), disc_key, reader.config)


def key_opens(reader: WuxReader, disc_key: bytes) -> bool:
    """Whether `disc_key` is this disc's key (its partition table decrypts)."""
    return _partition_table(reader, disc_key) is not None


def opening_key(reader: WuxReader, keys: list[bytes]) -> bytes | None:
    """The first of `keys` that is this disc's key (`key_opens`), or None. The table is read
    once for all of them: a zip member read backwards starts over from its beginning."""
    if not keys:
        return None
    raw = _raw_table(reader)
    return next((k for k in keys if _opened_table(raw, k, reader.config) is not None), None)


def _partitions(table: bytes, c: WiiUConfig) -> list[_Partition]:
    try:
        _, count = struct.unpack_from(c.partition_table_header, table)
        found = []
        for index in range(count):
            at = c.partition_entries_offset + index * c.partition_entry_bytes
            name, start = struct.unpack_from(c.partition_entry, table, at)
            text = name.split(b"\0", 1)[0].decode("ascii", errors="replace")
            found.append(_Partition(index, text, start * c.sector_bytes))
    except struct.error:
        raise WiiUError(f"the disc's partition table is damaged: {BAD_DUMP}") from None
    return found


def _partition_header(reader: WuxReader, partition: _Partition) -> tuple[int, ...]:
    """(header size, H3 table size, H3 table entries, file table size, file table sector)."""
    c = reader.config
    magic, *fields = struct.unpack(
        c.partition_header, reader.read(partition.start, struct.calcsize(c.partition_header))
    )
    if magic != bytes.fromhex(c.partition_magic):
        raise WiiUError(f"the disc's {partition.name} partition has no header: {BAD_DUMP}")
    return tuple(fields)


def _name(names: bytes, offset: int) -> str:
    end = names.find(b"\0", offset)
    if end < 0:
        raise ValueError("a name runs past the table")
    name = names[offset:end].decode("utf-8")
    if name in ("", ".", "..") or "/" in name or "\\" in name:
        raise ValueError("not a file name")
    return name


def _parse_fst(data: bytes, c: WiiUConfig) -> _Fst:
    """The file table: cluster starts (in sectors), folders and files (offsets in bytes)."""
    try:
        _, factor, cluster_count = struct.unpack_from(c.fst_header, data)
        cluster_bytes = struct.calcsize(c.fst_cluster_entry)
        clusters = [
            struct.unpack_from(c.fst_cluster_entry, data, c.fst_header_bytes + i * cluster_bytes)[0]
            for i in range(cluster_count)
        ]
        entries = c.fst_header_bytes + cluster_count * cluster_bytes
        entry_bytes = struct.calcsize(c.fst_entry)
        _, _, count, _, _ = struct.unpack_from(c.fst_entry, data, entries)
        names = data[entries + count * entry_bytes :]
        if entries + count * entry_bytes > len(data):
            raise ValueError("the entries run past the table")
        mask = (1 << c.fst_name_offset_bits) - 1
        # Open folders: (index after their last entry, path prefix); the root holds all.
        open_dirs = [(count, "")]
        dirs, files = [], []
        for index in range(1, count):
            word, offset, size, _, cluster = struct.unpack_from(
                c.fst_entry, data, entries + index * entry_bytes
            )
            while index >= open_dirs[-1][0]:
                open_dirs.pop()
            kind = word >> c.fst_name_offset_bits
            path = open_dirs[-1][1] + _name(names, word & mask)
            skipped = kind & c.fst_skip_flag
            if kind & c.fst_dir_flag:
                if size <= index or size > open_dirs[-1][0]:
                    raise ValueError("a folder ends outside its parent")
                open_dirs.append((size, path + "/"))
                if not skipped:
                    dirs.append(path)
            elif not skipped:
                files.append(_File(path, cluster, offset * factor, size))
    except (struct.error, ValueError, IndexError):
        raise WiiUError(DAMAGED_FST) from None
    return _Fst(clusters, dirs, files)


def _read_raw(reader: WuxReader, start: int, offset: int, size: int, key: bytes) -> bytes:
    """`size` bytes at `offset` in an SI cluster at `start`: each chunk decrypted on its own,
    its number the IV."""
    c = reader.config
    if size <= 0:
        return b""
    chunk = c.raw_chunk_bytes
    first, last = offset // chunk, (offset + size - 1) // chunk
    out = bytearray()
    for number in range(first, last + 1):
        at = start + number * chunk
        raw = reader.read(at, min(chunk, reader.size - at))
        raw = raw[: len(raw) - len(raw) % c.aes_block_bytes]
        out += _cipher(key, number.to_bytes(c.aes_block_bytes, "big")).decrypt(raw)
    skip = offset - first * chunk
    data = bytes(out[skip : skip + size])
    if len(data) != size:
        raise WiiUError(f"the disc's system partition runs past its end: {BAD_DUMP}")
    return data


def _system_files(
    reader: WuxReader, si: _Partition, game: _Partition, disc_key: bytes
) -> tuple[bytes, bytes]:
    """The game partition's ticket and TMD, from the SI partition."""
    c = reader.config
    _, _, _, fst_size, fst_sector = _partition_header(reader, si)
    padded = -(-fst_size // c.aes_block_bytes) * c.aes_block_bytes
    raw = reader.read(si.start + fst_sector * c.sector_bytes, padded)
    data = _cipher(disc_key, bytes(c.aes_block_bytes)).decrypt(raw)[:fst_size]
    if not data.startswith(bytes.fromhex(c.fst_magic)):
        raise WiiUError(f"the disc's system partition does not decrypt: {BAD_DUMP}")
    fst = _parse_fst(data, c)
    folder = format(game.index, c.si_folder_format)
    by_path = {f.path: f for f in fst.files}
    found = []
    for name in (c.ticket_name, c.tmd_name):
        entry = by_path.get(f"{folder}/{name}")
        if entry is None or entry.cluster >= len(fst.clusters):
            raise WiiUError(f"the disc's system partition has no {name} for the game partition")
        start = si.start + fst.clusters[entry.cluster] * c.sector_bytes
        found.append(_read_raw(reader, start, entry.offset, entry.size, disc_key))
    return found[0], found[1]


def _title_key(ticket: bytes, common_key: bytes, c: WiiUConfig) -> bytes:
    key_at, id_at = c.ticket_key_offset, c.ticket_title_id_offset
    encrypted = ticket[key_at : key_at + c.key_bytes]
    title_id = ticket[id_at : id_at + c.title_id_bytes]
    if len(encrypted) != c.key_bytes or len(title_id) != c.title_id_bytes:
        raise WiiUError(f"the game's ticket is damaged: {BAD_DUMP}")
    iv = title_id.ljust(c.aes_block_bytes, b"\0")
    return _cipher(common_key, iv).decrypt(encrypted)


def _read_tmd(tmd: bytes, c: WiiUConfig) -> tuple[TitleInfo, dict[int, _Content]]:
    try:
        (title_id,) = struct.unpack_from(c.tmd_title_id, tmd, c.tmd_title_id_offset)
        version, count = struct.unpack_from(c.tmd_version_count, tmd, c.tmd_version_offset)
        contents = {}
        for number in range(count):
            at = c.tmd_contents_offset + number * c.tmd_content_bytes
            content_id, index, kind, size, sha1 = struct.unpack_from(c.tmd_content, tmd, at)
            contents[index] = _Content(content_id, index, bool(kind & c.hashed_flag), size, sha1)
    except struct.error:
        raise WiiUError(f"the game's TMD is damaged: {BAD_DUMP}") from None
    return TitleInfo(format(title_id, c.title_id_format), version), contents


def _h3_hashes(header: bytes, index: int, h3_size: int, h3_entries: int, c: WiiUConfig) -> bytes:
    """The H3 hashes of content `index` (entry index + 1 of the table; the first entry is
    where the hashes start)."""
    entry = struct.calcsize(c.h3_table_entry)
    table = header[c.h3_table_offset : c.h3_table_offset + h3_entries * entry]
    table = table[: len(table) - len(table) % entry]
    offsets = [value for (value,) in struct.iter_unpack(c.h3_table_entry, table)]
    slot = index + 1
    if slot >= len(offsets):
        return b""
    end = offsets[slot + 1] if slot + 1 < len(offsets) else h3_size
    return header[c.h3_table_offset + offsets[slot] : c.h3_table_offset + end]


def _plain_chunks(
    reader: WuxReader, content: _Content, at: int, key: bytes, advance: Callable[[int], None]
) -> Iterator[tuple[int, bytes]]:
    """(payload offset, data) of a content that is one AES-CBC stream, checked whole."""
    c = reader.config
    block = c.aes_block_bytes
    padded = -(-content.size // block) * block
    cipher = _cipher(key, struct.pack(c.content_iv, content.index).ljust(block, b"\0"))
    digest = hashlib.sha1()
    step = max(c.read_chunk_bytes // block, 1) * block
    done = 0
    while done < padded:
        take = min(step, padded - done)
        data = cipher.decrypt(reader.read(at + done, take))[: content.size - done]
        digest.update(data)
        advance(take)
        yield done, data
        done += take
    if digest.digest() != content.sha1:
        raise _Mismatch()


def _hashed_chunks(
    reader: WuxReader,
    content: _Content,
    at: int,
    key: bytes,
    h3: bytes,
    advance: Callable[[int], None],
) -> Iterator[tuple[int, bytes]]:
    """(payload offset, data) of a hashed content, each block checked up to the TMD: its
    data by its H0 hash, each level's hashes by one of the level above, the H2 hashes by
    one of the content's H3 hashes, those by the TMD."""
    c = reader.config
    block, area, fan = c.hashed_block_bytes, c.hash_area_bytes, c.hash_fanout
    level = fan * HASH_SIZE
    # Blocks under one H3 hash.
    group = fan**c.hash_levels
    count = content.size // block
    if (
        content.size % block
        or hashlib.sha1(h3).digest() != content.sha1
        or len(h3) < -(-count // group) * HASH_SIZE
    ):
        raise _Mismatch()
    zero_iv = bytes(c.aes_block_bytes)
    per_read = max(c.read_chunk_bytes // block, 1)
    for first in range(0, count, per_read):
        raw = reader.read(at + first * block, min(per_read, count - first) * block)
        for number in range(first, min(first + per_read, count)):
            start = (number - first) * block
            hashes = _cipher(key, zero_iv).decrypt(raw[start : start + area])
            levels = [hashes[i * level : (i + 1) * level] for i in range(c.hash_levels)]
            slot = (number % fan) * HASH_SIZE
            data = _cipher(key, levels[0][slot : slot + c.aes_block_bytes]).decrypt(
                raw[start + area : start + block]
            )
            position = number * (block - area)
            chain = [data, *levels, h3]
            for depth in range(len(chain) - 1):
                at_parent = number // fan**depth
                if depth < c.hash_levels:
                    at_parent %= fan
                expected = chain[depth + 1][at_parent * HASH_SIZE : (at_parent + 1) * HASH_SIZE]
                if hashlib.sha1(chain[depth]).digest() != expected:
                    raise _Mismatch(position, len(data))
            advance(block)
            yield position, data


def _named(files: list[_File], content: _Content, mismatch: _Mismatch) -> str:
    """The files a mismatch falls in, for the message."""
    if mismatch.position is None:
        hit = files
    else:
        low, high = mismatch.position, mismatch.position + mismatch.size
        hit = [f for f in files if f.offset < high and f.offset + f.size > low] or files
    if not hit:
        return f"the game's content {content.content_id:08x}"
    names = sorted(f.path for f in hit)
    rest = len(names) - 1
    return names[0] + (f" (and {rest} other files in its content)" if rest else "")


def _write_content(
    chunks: Iterator[tuple[int, bytes]], files: list[_File], out_dir: Path, content: _Content
) -> None:
    """Stream a content's payload into the files it holds."""
    pending = sorted((f for f in files if f.size), key=lambda f: f.offset)
    for empty in (f for f in files if not f.size):
        (out_dir / empty.path).parent.mkdir(parents=True, exist_ok=True)
        (out_dir / empty.path).touch()
    active: list[tuple[_File, BinaryIO]] = []
    following = 0
    try:
        for position, data in chunks:
            end = position + len(data)
            while following < len(pending) and pending[following].offset < end:
                entry = pending[following]
                target = out_dir / entry.path
                target.parent.mkdir(parents=True, exist_ok=True)
                active.append((entry, target.open("wb")))
                following += 1
            view = memoryview(data)
            still = []
            for entry, handle in active:
                low = max(entry.offset, position)
                high = min(entry.offset + entry.size, end)
                if high > low:
                    handle.write(view[low - position : high - position])
                if entry.offset + entry.size > end:
                    still.append((entry, handle))
                else:
                    handle.close()
            active = still
    except _Mismatch as mismatch:
        message = f"{_named(files, content, mismatch)} does not match its hash: {BAD_DUMP}"
        raise WiiUError(message) from None
    finally:
        for _, handle in active:
            handle.close()
    if active or following < len(pending):
        past = (active[0][0] if active else pending[following]).path
        raise WiiUError(f"{past} runs past the end of its content: {BAD_DUMP}")


def decrypt_game(
    reader: WuxReader,
    disc_key: bytes,
    common_key: bytes,
    out_dir: Path,
    progress: Progress | None = None,
) -> TitleInfo:
    """Write the game partition's files under `out_dir` (created here; it must not exist).
    On any failure `out_dir` is removed and WiiUError (or the progress callback's own
    exception) is raised."""
    c = reader.config
    if len(common_key) != c.key_bytes:
        raise WiiUError(f"the Wii U common key is wrong: it must be {c.key_bytes} bytes")
    table = _partition_table(reader, disc_key)
    if table is None:
        raise WiiUError(WRONG_DISC_KEY)
    partitions = _partitions(table, c)
    si = next((p for p in partitions if p.name.startswith(c.si_prefix)), None)
    game = next((p for p in partitions if p.name.startswith(c.gm_prefix)), None)
    if si is None or game is None:
        raise WiiUError("the disc has no game partition")
    ticket, tmd = _system_files(reader, si, game, disc_key)
    title_key = _title_key(ticket, common_key, c)
    info, contents = _read_tmd(tmd, c)
    header_size, h3_size, h3_entries, fst_size, fst_sector = _partition_header(reader, game)
    header = reader.read(game.start, header_size)
    fst_content = contents.get(0)
    if fst_content is None or fst_content.hashed or fst_content.size < fst_size:
        raise WiiUError(f"the game's TMD is damaged: {BAD_DUMP}")
    fst_at = game.start + fst_sector * c.sector_bytes
    total = sum(content.size for content in contents.values())
    done = 0

    def advance(size: int) -> None:
        nonlocal done
        done += size
        if progress is not None:
            progress(done, total)

    parts = []
    try:
        for _, data in _plain_chunks(reader, fst_content, fst_at, title_key, advance):
            parts.append(data)
            if not parts[0].startswith(bytes.fromhex(c.fst_magic)):
                raise WiiUError(WRONG_COMMON_KEY)
    except _Mismatch:
        raise WiiUError(f"the game's file table does not match its hash: {BAD_DUMP}") from None
    fst = _parse_fst(b"".join(parts)[:fst_size], c)
    by_cluster: dict[int, list[_File]] = {}
    for entry in fst.files:
        if entry.cluster not in contents or entry.cluster >= len(fst.clusters):
            raise WiiUError(DAMAGED_FST)
        by_cluster.setdefault(entry.cluster, []).append(entry)

    def location(content: _Content) -> int:
        """Content 0 is the file table; the others start at their cluster."""
        if content.index == 0:
            return fst_at
        if content.index >= len(fst.clusters):
            raise WiiUError(DAMAGED_FST)
        return game.start + fst.clusters[content.index] * c.sector_bytes

    # In disc order, so a zip member is read forwards.
    ordered = sorted((v for v in contents.values() if v.index), key=location)
    out_dir.mkdir(parents=True)
    try:
        for folder in fst.dirs:
            (out_dir / PurePosixPath(folder)).mkdir(parents=True, exist_ok=True)
        _write_content(iter([(0, b"".join(parts))]), by_cluster.get(0, []), out_dir, fst_content)
        for content in ordered:
            at = location(content)
            if content.hashed:
                h3 = _h3_hashes(header, content.index, h3_size, h3_entries, c)
                chunks = _hashed_chunks(reader, content, at, title_key, h3, advance)
            else:
                chunks = _plain_chunks(reader, content, at, title_key, advance)
            _write_content(chunks, by_cluster.get(content.index, []), out_dir, content)
    except BaseException:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise
    return info
