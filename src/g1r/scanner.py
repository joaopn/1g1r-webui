"""Scanning a platform folder: inventory its files and archive members, then identify
them against the DAT.

Identification is igir's checksum match first; for files igir leaves unmatched on
platforms with copier headers, the header-stripped data is looked up by CRC and size, and
on platforms with several byte orders, a swapped file's data in the native order. A Wii U
.wua, which igir cannot read, is matched by the disc the Wii U list holds for it: found by
the .wua's own checksum, else by the folder checksum of the game folder it holds.
Without an active DAT the scan still takes the inventory, which is all conversion needs.
"""

import fnmatch
import json
import os
import shutil
import sqlite3
import time
import zipfile
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path, PurePosixPath

from g1r import (
    archives,
    cards,
    conversion,
    fuzzy,
    hasheous,
    hashing,
    igir,
    journal,
    mounts,
    moves,
    nca,
    stopping,
    terminal,
    titledb,
    titles,
    wiiu,
)
from g1r.config import Settings
from g1r.conversion import ZIP_SUFFIX
from g1r.dat_registry import DatRegistry
from g1r.dats import Dat
from g1r.filecache import FileCache, step
from g1r.hashing import (
    CHD_SUFFIX,
    RVZ_SUFFIX,
    ContentHash,
    chd_identity,
    content_hashes,
    magic_length,
    payload_count,
    probe_sha1,
    rvz_identity,
    word_bytes,
)
from g1r.library import FolderEntry, Library, LibraryStore

METHOD_CHECKSUM = "dat-checksum"
METHOD_HEADERLESS = "dat-headerless"
METHOD_TITLE_ID = "title-id"
# identity.dat_sha1 of an identification that needed no DAT (title IDs).
NO_DAT = ""
METHOD_DUPLICATE = "duplicate"
METHOD_HASHEOUS = "hasheous"  # also in grouping.SINGLE_FILE_METHODS
METHOD_FUZZY = "fuzzy"  # also in grouping.SINGLE_FILE_METHODS
METHOD_MANUAL = "manual"
CHECKSUM_SCORE = 1.0
# The folder a .wua made elsewhere is unpacked into, inside its work folder.
WUA_UNPACKED = "unpacked"

# (settings, dat file, folder[, merge=mode]) -> report rows
ReportRunner = Callable[..., list[igir.ReportRow]]


class ConvertFirst(Exception):
    """A scan stops after its check: files are not in the target format yet."""


class ScanError(RuntimeError):
    """The scan could not start or finish; the message is shown on the folder page."""


class Progress:
    """How far a running scan is: its step, for a step that goes file by file how many files
    are done, and for a step that waits on an external program its command (and every
    command the scan ran with the screen it drew, kept after it ends). Written to the scan's
    row at most every `interval` seconds, and always when a step starts or ends or a command
    starts or ends. Without a connection nothing is written."""

    def __init__(
        self,
        conn: sqlite3.Connection | None = None,
        scan_id: int | None = None,
        interval: float = 0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.conn = conn
        self.scan_id = scan_id
        self.interval = interval
        self.clock = clock
        self.name: str | None = None
        self.done: int | None = None
        self.total: int | None = None
        self.command: str | None = None
        # {"command": ..., "output": [lines of [text, style] runs]} per command, in order.
        self.commands: list[dict] = []
        self.written = clock()

    def stage(self, name: str, total: int | None = None) -> None:
        self.name, self.total, self.command = name, total, None
        self.done = None if total is None else 0
        self._write()

    def running(self, command: str) -> None:
        """The step now waits on this command (until the next step)."""
        self.command = command
        self.commands.append({"command": command, "output": []})
        self._write()

    def drawn(self, lines: list[list[terminal.Segment]], final: bool) -> None:
        """The screen the running command drew so far (`final`: all it drew)."""
        if self.commands:
            self.commands[-1]["output"] = lines
            if final or self.clock() - self.written >= self.interval:
                self._write()

    def changed(self, count: int) -> None:
        """How many ROM files the run's listing found new, changed or gone."""
        if self.conn is not None:
            self.conn.execute("UPDATE scan SET changes = ? WHERE id = ?", (count, self.scan_id))

    def each[T](self, name: str, items: Iterable[T]) -> Iterator[T]:
        """The items, counting each one done as the loop moves past it."""
        items = list(items)
        self.stage(name, len(items))
        for item in items:
            yield item
            self.done = (self.done or 0) + 1
            if self.done == self.total or self.clock() - self.written >= self.interval:
                self._write()

    def _write(self) -> None:
        self.written = self.clock()
        if self.conn is None:
            return
        self.conn.execute(
            "UPDATE scan SET stage = ?, files_done = ?, files_total = ?, command = ?, "
            "commands = ? WHERE id = ?",
            (
                self.name,
                self.done,
                self.total,
                self.command,
                json.dumps(self.commands) if self.commands else None,
                self.scan_id,
            ),
        )


@dataclass(frozen=True)
class InventoryFile:
    rel_path: str
    size: int
    mtime_ns: int
    kind: str


def matching_pattern(name: str, patterns: list[str]) -> str | None:
    lowered = name.lower()
    return next((p for p in patterns if fnmatch.fnmatchcase(lowered, p.lower())), None)


def is_ignored(name: str, patterns: list[str]) -> bool:
    return matching_pattern(name, patterns) is not None


def ignored_by(rel_path: str, patterns: list[str], ignored_files: Collection[str]) -> str | None:
    """Why the folder's ignore list leaves this file out: "file" (listed by its path), the
    first pattern its name matches, "hidden" (a dot file), or None (not on the list now)."""
    name = PurePosixPath(rel_path).name
    if rel_path in ignored_files:
        return "file"
    if pattern := matching_pattern(name, patterns):
        return pattern
    return "hidden" if name.startswith(".") else None


def inventory(
    settings: Settings,
    root: Path,
    platform: str,
    ignored: list[str],
    ignored_files: Collection[str] = (),
):
    """The folder's files and their kind; `ignored` are filename patterns, `ignored_files`
    exact paths in the folder."""
    profile = settings.platforms.profiles[platform]
    roms = {e.lower() for e in profile.rom_extensions}
    archives = {e.lower() for e in settings.platforms.archive_extensions}
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        if Path(dirpath) == root and profile.disc_keys_dir in dirnames:
            # The set's disc keys (Wii U): not ROMs, never listed or counted.
            dirnames.remove(profile.disc_keys_dir)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            stat = path.stat()
            extension = path.suffix.lower().lstrip(".")
            rel = PurePosixPath(path.relative_to(root).as_posix())
            if is_ignored(name, ignored) or name.startswith(".") or str(rel) in ignored_files:
                kind = "ignored"
            elif extension in roms:
                kind = "rom"
            elif extension in archives:
                kind = "archive"
            else:
                kind = "other"
            files.append(InventoryFile(str(rel), stat.st_size, stat.st_mtime_ns, kind))
    return files


# DAT lookups by CRC32 and size -------------------------------------------------


def _look(index: dict[tuple[str, int], set[str]], keys: list[list]) -> set[str]:
    found: set[str] = set()
    for crc, size in keys:
        found |= index.get((crc, size), set())
    return found


def _crc_index(dat: Dat) -> dict[tuple[str, int], set[str]]:
    index: dict[tuple[str, int], set[str]] = {}
    for game in dat.games:
        for rom in game.roms:
            if rom.crc and rom.size is not None:
                index.setdefault((rom.crc, rom.size), set()).add(game.name)
    return index


def _disc_index(dat: Dat) -> dict[tuple[str, int], set[str]]:
    """Games by (SHA-1, size) of each ROM that has a SHA-1, else by (CRC32, size)."""
    index: dict[tuple[str, int], set[str]] = {}
    for game in dat.games:
        for rom in game.roms:
            checksum = rom.sha1 or rom.crc
            if checksum and rom.size is not None:
                index.setdefault((checksum, rom.size), set()).add(game.name)
    return index


# Byte orders ----------------------------------------------------------------------


def read_byte_orders(
    settings: Settings, platform: str, root: Path, files, members, progress=None, cache=None
) -> dict:
    """rel_path -> word length to reverse, for each file whose single ROM (bare, or the one
    ROM member of a zip) starts with a swapped order's magic. 7z is not read."""
    config = settings.byte_orders.get(platform)
    if config is None:
        return {}
    exts = {e.lower() for e in settings.platforms.profiles[platform].rom_extensions}
    roms_inside: dict[str, list[str]] = {}
    for rel, member in members:
        if PurePosixPath(member.name).suffix.lower().lstrip(".") in exts:
            roms_inside.setdefault(rel, []).append(member.name)
    length = magic_length(config)
    cache = cache or FileCache(None, "")
    name = step("byte-order", config, sorted(exts))

    def read(f: InventoryFile) -> int | None:
        head = None
        try:
            if f.kind == "rom":
                with (root / f.rel_path).open("rb") as handle:
                    head = handle.read(length)
            elif (
                f.rel_path.lower().endswith(ZIP_SUFFIX)
                and len(roms_inside.get(f.rel_path, [])) == 1
            ):
                with (
                    zipfile.ZipFile(root / f.rel_path) as z,
                    z.open(roms_inside[f.rel_path][0]) as m,
                ):
                    head = m.read(length)
        except (OSError, zipfile.BadZipFile, KeyError):
            return None
        return word_bytes(config, head) if head else None

    found = {}
    for f in (progress or Progress()).each("Reading byte orders", files):
        word = cache.get(f, name, lambda f=f: read(f))
        if word is not None:
            found[f.rel_path] = word
    return found


# Card images ----------------------------------------------------------------------


def read_cards(
    settings: Settings,
    platform: str,
    root: Path,
    files,
    members,
    progress=None,
    cache=None,
    open_member: archives.MemberOpener = archives.open_seven_zip_member,
) -> dict:
    """rel_path -> (CardInfo, archive member or None) for each card image the platform's
    header format recognises: a bare file, or a zip's or 7z's one ROM member."""
    profile = settings.platforms.profiles[platform]
    config = settings.card_images.get(profile.card_image or "")
    if config is None:
        return {}
    exts = {e.lower() for e in profile.rom_extensions}
    inside: dict[str, list[archives.Member]] = {}
    for rel, member in members:
        if PurePosixPath(member.name).suffix.lower().lstrip(".") in exts:
            inside.setdefault(rel, []).append(member)
    cache = cache or FileCache(None, "")
    name = step("card", config, sorted(exts))

    def stream(path: Path, member: str):
        return open_member(settings, path, member)

    def read(f: InventoryFile, member: str | None, size: int) -> list | None:
        try:
            info = cards.read_ncsd(config, root / f.rel_path, member, size, stream)
        except archives.ArchiveError:
            return None
        if info is None:
            return None
        return [
            info.image_size,
            info.data_size,
            info.encrypted,
            info.product_code,
            info.seed,
            info.program_id,
        ]

    found = {}
    for f in (progress or Progress()).each("Reading card headers", files):
        if f.kind == "rom":
            member, size = None, f.size
        elif f.kind == "archive" and len(inside.get(f.rel_path, [])) == 1:
            member, size = inside[f.rel_path][0].name, inside[f.rel_path][0].size
        else:
            continue
        info = cache.get(f, name, lambda f=f, member=member, size=size: read(f, member, size))
        if info is not None:
            found[f.rel_path] = (cards.CardInfo(*info), member)
    return found


# The scan ------------------------------------------------------------------------


# A folder's runs (scan.kind): Check files reads what conversion needs and hashes nothing;
# Scan does that, then identifies the files with nothing left to convert.
CHECK = "check"
IDENTIFY = "identify"
# Per-file tables a check writes, and those identification writes (the rest of a file's
# rows: folder_file and its cascade, and the file cache).
INVENTORY_TABLES = ("archive_member", "archive_problem", "card_info", "file_note", "byte_order")
IDENTIFICATION_TABLES = (
    "identity",
    "content_hash",
    "lookup_result",
    "payload_hash",
    "suggestion",
    "content_check",
)


@dataclass
class Inventory:
    library: Library
    folder: FolderEntry
    root: Path
    files: list[InventoryFile]
    found: "Found"


# A suggestion from the card's product code ranks above every name-based one.
SERIAL_SCORE = 1.0


class Scanner:
    def __init__(
        self,
        settings: Settings,
        store: LibraryStore,
        registry: DatRegistry,
        report_runner: ReportRunner | None = None,
        seven_zip: archives.SevenZipRunner = archives.run_seven_zip,
        lookup_post: hasheous.Post = hasheous.http_post,
        read_chd: hashing.ChdReader = hashing.chd_track_hashes,
        read_rvz: hashing.RvzReader = hashing.rvz_disc_hash,
        open_member: archives.MemberOpener = archives.open_seven_zip_member,
    ):
        self.settings = settings
        self.store = store
        self.registry = registry
        self.report_runner = report_runner or igir.run_report
        self.seven_zip = seven_zip
        self.lookup_post = lookup_post
        self.read_chd = read_chd
        self.read_rvz = read_rvz
        self.open_member = open_member

    def start(
        self, conn: sqlite3.Connection, label: str, kind: str = IDENTIFY, auto: bool = False
    ) -> int:
        """Record a run; `auto` when the app started it on its own (auto-check)."""
        reason = journal.busy(conn, label)
        if reason:
            raise ScanError(reason)
        return conn.execute(
            "INSERT INTO scan (folder_label, status, kind, auto) VALUES (?, 'running', ?, ?)",
            (label, kind, int(auto)),
        ).lastrowid

    def run(
        self,
        conn: sqlite3.Connection,
        scan_id: int,
        label: str,
        rematch: bool = False,
        full: bool = False,
        kind: str = IDENTIFY,
    ) -> None:
        """`kind`: CHECK (what conversion needs, nothing hashed) or IDENTIFY (that, then the
        identification of files with nothing left to convert). `full`: read every file again,
        ignoring what earlier scans read (this app's cache and igir's), for files changed in a
        way their size and mtime do not show. `rematch`: identify only the files that are not
        matched yet, asking the online lookups again; matched files keep their identity."""
        progress = Progress(conn, scan_id, self.settings.jobs.progress_interval_seconds)
        try:
            if kind == CHECK:
                message = self._check(conn, label, progress)
            else:
                try:
                    message = self._scan(conn, label, rematch, progress, full)
                except ConvertFirst as stopped:
                    # Recorded as the check it was: the set still needs its scan.
                    conn.execute("UPDATE scan SET kind = ? WHERE id = ?", (CHECK, scan_id))
                    message = str(stopped)
            self._finish(conn, scan_id, "done", message)
        except (ScanError, igir.IgirError, mounts.FolderPathError, OSError) as exc:
            self._finish(conn, scan_id, "failed", str(exc))
        except Exception as exc:  # a background job must never stay 'running'
            self._finish(conn, scan_id, "failed", f"unexpected error: {exc!r}")
            raise

    def _finish(self, conn, scan_id, status, message) -> None:
        conn.execute(
            "UPDATE scan SET status = ?, message = ?, "
            "stage = NULL, files_done = NULL, files_total = NULL, command = NULL, "
            "finished_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ?",
            (status, message, scan_id),
        )

    def _inventory(self, conn, label: str, progress: Progress, full: bool) -> "Inventory":
        """The folder's files and what conversion decides on: archive listings, byte orders,
        card headers. Nothing is hashed."""
        library = self.store.load()
        folder: FolderEntry | None = library.folder(label)
        if folder is None:
            raise ScanError("the folder is no longer in the library")
        root = mounts.resolve(self.settings, folder.mount, folder.path)
        if not root.is_dir():
            raise ScanError(f"{root} is not available")
        progress.stage("Listing files")
        files = inventory(
            self.settings,
            root,
            folder.platform,
            self.store.ignored_patterns(folder),
            set(folder.ignored_files),
        )
        cache = FileCache(conn, label, reuse=not full)
        with cache.kept(conn):
            found = Found(*self._members(root, files, progress, cache), cache=cache)
            found.byte_orders = read_byte_orders(
                self.settings, folder.platform, root, files, found.members, progress, cache
            )
            found.cards = read_cards(
                self.settings,
                folder.platform,
                root,
                files,
                found.members,
                progress,
                cache,
                self.open_member,
            )
        return Inventory(library, folder, root, files, found)

    def waiting(self, conn, library: Library, folder: FolderEntry, root: Path | None) -> set[str]:
        """The folder's files waiting for a conversion (as the Conversion page proposes)."""
        target = self.settings.platforms.targets[self.store.target_for(library, folder.platform)]
        rows = conversion.rows(
            self.settings,
            conn,
            folder.label,
            folder.platform,
            target,
            delete_originals=folder.delete_originals,
            root=root,
        )
        return conversion.waiting(rows)

    def _check(self, conn, label: str, progress: Progress) -> str:
        """Check files: what conversion needs, stored; identification is left as it was."""
        found_files = self._inventory(conn, label, progress, full=False)
        with found_files.found.cache.kept(conn):
            progress.stage("Saving")
            changes = self._store_inventory(conn, label, found_files.files, found_files.found)
            progress.changed(changes)
        found_files.found.cache.save(conn, {f.rel_path for f in found_files.files})
        waiting = self.waiting(conn, found_files.library, found_files.folder, found_files.root)
        roms = [f for f in found_files.files if f.kind in ("rom", "archive")]
        left = sum(1 for f in roms if f.rel_path in waiting)
        news = f"{changes} new, changed or gone" if changes else "nothing new"
        return f"{len(roms)} ROM files checked, {news}; {left} to convert"

    def _scan(
        self,
        conn: sqlite3.Connection,
        label: str,
        rematch: bool,
        progress: Progress,
        full: bool = False,
    ) -> str:
        """Scan: the check, then the identification of the files with nothing left to convert
        (a file waiting for a conversion is identified once it is converted). `rematch`: only
        of the files no earlier scan or manual match identified. A scan that fails part-way
        (an online lookup that breaks off, igir failing on a later DAT) keeps what it read,
        so the next quick scan starts from there."""
        found_files = self._inventory(conn, label, progress, full)
        with found_files.found.cache.kept(conn):
            return self._identify(conn, label, rematch, progress, full, found_files)

    def _identify(
        self,
        conn: sqlite3.Connection,
        label: str,
        rematch: bool,
        progress: Progress,
        full: bool,
        found_files: "Inventory",
    ) -> str:
        """`_scan` after the files are listed: store the listing, then identify."""
        library, folder, root, files, found = (
            found_files.library,
            found_files.folder,
            found_files.root,
            found_files.files,
            found_files.found,
        )
        progress.changed(self._store_inventory(conn, label, files, found))
        found.cache.save(conn, {f.rel_path for f in files})
        waiting = self.waiting(conn, library, folder, root)
        candidates = [f for f in files if f.kind in ("rom", "archive")]
        left = sum(1 for f in candidates if f.rel_path in waiting)
        if left:
            raise ConvertFirst(f"{left} files to convert or discard first; nothing identified")
        final = [f for f in files if f.rel_path not in waiting]
        # The files this scan identifies; with `rematch`, the matched ones count as found.
        again = final
        if rematch:
            matched = self._matched(conn, label, found)
            again = [f for f in final if f.rel_path not in matched]
        todo = [f for f in again if f.kind in ("rom", "archive")]
        if rematch and not todo:
            return "every ROM file is matched; nothing to match again"
        igir_cache = igir.cache_path(self.settings, label)
        if full:
            igir_cache.unlink(missing_ok=True)
        run_igir = {
            "cache": igir_cache,
            "timeout": igir.time_limit(self.settings, sum(f.size for f in files)),
            "threads": self.store.igir_threads(library),
        }
        if rematch and len(todo) <= self.settings.igir.max_input_files:
            run_igir["files"] = [root / f.rel_path for f in todo]
        if self.settings.platforms.profiles[folder.platform].excess_files:
            run_igir["excess"] = True
        every = [e for e in self.registry.entries(conn, library, folder.platform) if e.on]
        if self.settings.platforms.profiles[folder.platform].title_ids:
            names = self.registry.titledb_titles(conn, library, folder.platform)
            contents = self.registry.titledb_contents(folder.platform)
            self._title_ids(root, again, found, progress, names, contents)
        # titledb files name title IDs; they hold no checksums to match files against.
        entries = [e for e in every if not e.titledb]
        dats = [(e, self.registry.load(e.version)) for e in entries if e.version is not None]
        first = next((e.version for e in every if e.version is not None), None)
        if not dats and found.identified:
            # Title IDs identify without a DAT.
            progress.stage("Saving")
            self._store_identity(conn, label, again, found)
            found.cache.save(conn, {f.rel_path for f in files})
            self._record_dat(conn, label, first)
            identified = sum(1 for f in candidates if f.rel_path not in waiting)
            return f"{len(found.identified)} of {identified} files identified by title ID"
        if not dats:
            progress.stage("Saving")
            self._store_identity(conn, label, again, found)
            found.cache.save(conn, {f.rel_path for f in files})
            self._record_dat(conn, label, first)
            return (
                f"inventory only, {len(files)} files: this platform has no active DAT, so "
                f"nothing was identified (add one in Settings → DATs)"
            )
        # Read only when a DAT can match them: a .wua made elsewhere is unpacked for it.
        found.discs = self._listed_discs(conn, root, final, found, progress)
        parts = {
            e.lower() for e in self.settings.platforms.profiles[folder.platform].part_extensions
        }
        roms = [f for f in final if f.kind in ("rom", "archive")]

        def unmatched() -> list[InventoryFile]:
            # A cue sheet or track the DATs miss waits for conversion: not hashed, not looked
            # up online, not suggested.
            return [
                f
                for f in roms
                if f.rel_path not in found.identified and not _part(f.rel_path, parts)
            ]

        # Names for suggestions and manual matches: every DAT's, the first DAT
        # listing a name being the one it is read with.
        dat_of_name: dict[str, str] = {}
        for entry, dat in dats:
            for game in dat.games:
                dat_of_name.setdefault(game.name, entry.version["sha1"])
        notes: list[str] = []
        duplicates_checked = False
        for entry in entries:
            if entry.lookup:
                if not duplicates_checked:
                    self._duplicates(root, folder.platform, final, found, progress)
                    duplicates_checked = True
                notes += self._look_up(
                    conn,
                    library,
                    folder.platform,
                    root,
                    unmatched(),
                    found,
                    rematch,
                    progress,
                    entry.id,
                    set(dat_of_name),
                )
                continue
            dat = next(d for e, d in dats if e is entry)
            named = f" ({self._source_label(entry)})" if len(dats) > 1 else ""
            self._dat_pass(
                entry, dat, named, folder.platform, root, roms, unmatched, found, progress, run_igir
            )
        if not duplicates_checked:
            self._duplicates(root, folder.platform, final, found, progress)
        if library.lookups.hasheous:
            # With lookups on, every file still unmatched shows the hashes they send.
            self._hash(
                folder.platform, root, unmatched(), found, progress, "Hashing unmatched files"
            )
        self._suggest(dat_of_name, [d for _, d in dats], unmatched(), found, progress)
        progress.stage("Saving")
        self._apply_manual(conn, label, again, found, dat_of_name)
        self._store_identity(conn, label, again, found)
        found.cache.save(conn, {f.rel_path for f in files})
        self._record_dat(conn, label, first)
        counted = todo if rematch else roms
        now = [f.rel_path for f in counted if f.rel_path in found.identified]
        summary = [
            f"{len(now)} of {len(counted)} unmatched ROM files matched"
            if rematch
            else f"{len(now)} of {len(counted)} ROM files identified"
        ]
        by_dat = Counter(found.dat_of[rel] for rel in now if found.dat_of.get(rel))
        if len(by_dat) > 1:
            summary.append(
                ", ".join(
                    f"{by_dat[e.version['sha1']]} by {self._source_label(e)}"
                    for e, _ in dats
                    if by_dat[e.version["sha1"]]
                )
            )
        online = sum(1 for rel in now if found.identified[rel] == METHOD_HASHEOUS)
        if online:
            summary.append(f"{online} of them via Hasheous")
        return "; ".join(summary + notes)

    def _listed_discs(
        self, conn, root: Path, files, found: "Found", progress: Progress
    ) -> dict[str, ContentHash]:
        """The disc of each .wua among `files`, from the Wii U list: by the .wua's own size
        and SHA-1, else (a .wua made by Cemu or another tool) by the folder checksum of a
        game folder it holds, read once by unpacking it. Both are cached per file."""
        wuas = [f for f in files if f.rel_path.lower().endswith(self._wua_suffix)]
        chunk = self.settings.hashing.chunk_bytes
        discs: dict[str, ContentHash] = {}
        for f in progress.each("Reading .wua checksums", wuas):
            sha1 = found.cache.get(
                f,
                step(wiiu.WUA_SHA1_STEP),
                lambda f=f: wiiu.file_sha1(root / f.rel_path, chunk, stopping.check),
            )
            row = conn.execute(
                "SELECT disc_size, disc_crc32, disc_md5, disc_sha1 FROM wiiu_list "
                "WHERE wua_size = ? AND wua_sha1 = ?",
                (f.size, sha1),
            ).fetchone()
            if row is not None:
                discs[f.rel_path] = ContentHash(hashing.FULL, *row)
        elsewhere = [f for f in wuas if f.rel_path not in discs]
        for f in progress.each("Unpacking .wua files made elsewhere", elsewhere):
            try:
                sums = found.cache.get(
                    f, step("wua-folders"), lambda f=f: self._folder_sums(root / f.rel_path, f.size)
                )
            except wiiu.WiiUError:
                # Unreadable: no record, tried again by the next scan.
                continue
            for folder_sha1 in sums:
                row = conn.execute(
                    "SELECT disc_size, disc_crc32, disc_md5, disc_sha1 FROM wiiu_list "
                    "WHERE folder_sha1 = ?",
                    (folder_sha1,),
                ).fetchone()
                if row is not None:
                    discs[f.rel_path] = ContentHash(hashing.FULL, *row)
                    break
        return discs

    def _folder_sums(self, wua: Path, size: int) -> list[str]:
        """The folder checksum of each folder at the top of a .wua (a game, its update, its
        DLC; a hidden folder is never a title), read from a copy unpacked into its work
        folder beside it and deleted right after. WiiUError when it cannot be unpacked."""
        work = moves.work_path(self.settings.apply, wua)
        # Left by an interrupted scan: the scan holds the set, nothing else writes there.
        shutil.rmtree(work, ignore_errors=True)
        try:
            work.mkdir()
            unpacked = work / WUA_UNPACKED
            wiiu.run_zarchive(self.settings.zarchive, wua, unpacked, size)
            folders = sorted(unpacked.iterdir()) if unpacked.is_dir() else []
            return [
                wiiu.read_tree(
                    folder, self.settings.hashing.chunk_bytes, stopping.check, per_file=False
                ).checksum
                for folder in folders
                if folder.is_dir() and not folder.is_symlink() and not folder.name.startswith(".")
            ]
        except OSError as exc:
            raise wiiu.WiiUError(str(exc)) from exc
        finally:
            shutil.rmtree(work, ignore_errors=True)

    @staticmethod
    def _matched(conn, label: str, found: "Found") -> set[str]:
        """The folder's files an earlier scan or a manual match identified, entered in `found`
        as identified: the identification steps then pass them by, and duplicates still see
        their games."""
        matched: set[str] = set()
        for rel, game, method, score, dat_sha1 in conn.execute(
            "SELECT i.rel_path, i.game_name, i.method, i.score, i.dat_sha1 FROM identity i "
            "JOIN folder_file f USING (folder_label, rel_path) "
            "WHERE i.folder_label = ? AND f.place = 'folder'",
            (label,),
        ):
            found.identify(rel, {game}, method, score, dat_sha1)
            matched.add(rel)
        return matched

    @property
    def _wua_suffix(self) -> str:
        return f".{self.settings.wiiu.archive_extension}"

    def _source_label(self, entry) -> str:
        source = self.settings.dats.sources.get(entry.id)
        return source.label if source else entry.id

    def _dat_pass(
        self, entry, dat: Dat, named, platform, root, roms, unmatched, found, progress, run_igir
    ) -> None:
        """One DAT's turn: igir's checksum match (on platforms whose files igir reads), the
        Wii U list's discs, then the header-stripped check, on the files no earlier step
        identified. `run_igir`: the folder's igir cache and time limit."""
        sha1 = entry.version["sha1"]
        if self.settings.platforms.profiles[platform].igir_reads:
            self._igir_pass(entry, dat, platform, root, roms, found, progress, run_igir, named)
        recorded = [f for f in unmatched() if f.rel_path in found.discs]
        if recorded:
            # A .wua (Wii U), which igir cannot read: its disc, from the Wii U list.
            index = _disc_index(dat)
            for f in progress.each(f"Matching Wii U discs{named}", recorded):
                disc = found.discs[f.rel_path]
                games = index.get((disc.sha1, disc.size), set())
                games |= index.get((disc.crc32, disc.size), set())
                found.identify(f.rel_path, games, METHOD_CHECKSUM, dat=sha1)
        if self.settings.headers.get(platform):
            # igir matches a headered file, but not a headered ROM inside a zip.
            index = _crc_index(dat)
            self._hash(platform, root, unmatched(), found, progress, f"Hashing{named}")
            for f in progress.each(f"Checking header-stripped data{named}", unmatched()):
                keys = [
                    [h.crc32, h.size]
                    for h in self._content_hashes(platform, root, f, found)
                    if h.variant.split(":")[0] == hashing.HEADERLESS
                ]
                found.identify(f.rel_path, _look(index, keys), METHOD_HEADERLESS, dat=sha1)

    def _igir_pass(
        self, entry, dat: Dat, platform, root, roms, found, progress, run_igir, named
    ) -> None:
        """igir's checksum match of the DAT over the folder, for the files not identified."""
        sha1 = entry.version["sha1"]
        dat_file = self.settings.paths.data_dir / entry.version["file"]
        modes = self.settings.platforms.profiles[platform].igir_merge_modes
        # igir reports nothing until it is done: this step has no file count.
        progress.stage(f"Matching checksums with igir{named}")
        if modes:
            # Arcade: each mode identifies the sets built its way; none misidentifies.
            by_path: dict[str, set[str]] = {}
            for mode in modes:
                found_now = igir.identified_files(
                    self.report_runner(
                        self.settings,
                        dat_file,
                        root,
                        merge=mode,
                        started=progress.running,
                        drawn=progress.drawn,
                        **run_igir,
                    )
                )
                for path, games in found_now.items():
                    by_path.setdefault(path, set()).update(games)
        else:
            by_path = igir.identified_files(
                self.report_runner(
                    self.settings,
                    dat_file,
                    root,
                    started=progress.running,
                    drawn=progress.drawn,
                    **run_igir,
                )
            )
        if run_igir.get("excess"):
            by_path = _without_other_roms(self.settings, platform, root, dat, by_path, found)
        for f in roms:
            if f.rel_path not in found.identified:
                found.identify(
                    f.rel_path,
                    by_path.get(str(root / f.rel_path), set()),
                    METHOD_CHECKSUM,
                    dat=sha1,
                )

    def _content_hashes(self, platform, root, f: InventoryFile, found: "Found") -> list:
        """A file's hashes (CRC32, MD5, SHA1 of each ROM payload, header-stripped too; a
        CHD's data track, an RVZ's disc): read once, then from the scan cache while the file
        is unchanged. Every step that needs a file's hashes asks here."""
        if f.rel_path not in found.hashes:
            found.hashes[f.rel_path] = self._read_hashes(platform, root, f, found)
        return found.hashes[f.rel_path]

    def _read_hashes(self, platform, root, f: InventoryFile, found: "Found") -> list:
        """`_content_hashes` without storing the result: safe to run for several files at
        once (each touches only its own cache entry)."""
        if f.rel_path.lower().endswith(self._wua_suffix):
            # Never read: its disc from the Wii U list, if it is there.
            return content_hashes(
                self.settings, platform, root / f.rel_path, recorded=found.discs.get(f.rel_path)
            )
        profile = self.settings.platforms.profiles[platform]
        name = step(
            "content-hashes",
            profile.rom_extensions,
            self.settings.headers.get(platform, []),
            self.settings.lookups.chd,
            self.settings.dolphin,
        )
        return [
            ContentHash(**h)
            for h in found.cache.get(
                f,
                name,
                lambda: [
                    asdict(h)
                    for h in content_hashes(
                        self.settings,
                        platform,
                        root / f.rel_path,
                        self.read_chd,
                        self.read_rvz,
                    )
                ],
            )
        ]

    def _hash(self, platform, root, files, found: "Found", progress, stage: str) -> None:
        """CRC32, MD5 and SHA1 of each file's ROM data, `hashing.workers` files at a time.
        Later steps then read them from `found.hashes`."""
        todo = [f for f in files if f.rel_path not in found.hashes]
        pool = ThreadPoolExecutor(max_workers=self.settings.hashing.workers)
        try:
            jobs = [(f, pool.submit(self._read_hashes, platform, root, f, found)) for f in todo]
            for f, job in progress.each(stage, jobs):
                found.hashes[f.rel_path] = job.result()
        finally:
            # A failure stops the files not started yet instead of hashing them for nothing.
            pool.shutdown(cancel_futures=True)

    def _why_no_hashes(self, f: InventoryFile, found: "Found") -> str:
        """Why an unmatched file has nothing to look up."""
        if f.rel_path.lower().endswith(CHD_SUFFIX):
            return "the disc's tracks could not be read"
        if f.rel_path.lower().endswith(RVZ_SUFFIX):
            return "the disc could not be read"
        if f.rel_path.lower().endswith(self._wua_suffix):
            return "not in the Wii U list (its disc was never converted here)"
        if any(
            rel == f.rel_path and member.name.lower().endswith(RVZ_SUFFIX)
            for rel, member in found.members
        ):
            return "an RVZ inside an archive: convert it first"
        return "no ROM data to look up"

    def _look_up(
        self, conn, library, platform, root, unmatched, found, refresh, progress, service, dat_names
    ) -> list[str]:
        """Hasheous's turn: hash what is still unmatched and ask it, when switched on."""
        if service != hasheous.SERVICE or not library.lookups.hasheous:
            return []
        profile = self.settings.platforms.profiles[platform]
        where = hasheous.platform(profile, dat_names)
        self._hash(platform, root, unmatched, found, progress, "Hashing unmatched files")
        notes = []
        for f in progress.each("Looking up unmatched files on Hasheous", unmatched):
            hashes = found.hashes[f.rel_path]
            skipped = None
            if not hashes:
                skipped = self._why_no_hashes(f, found)
            elif payload_count(hashes) > 1:
                # One answer would name one game and hide the others in the archive.
                skipped = "several ROM files in one archive"
            if skipped:
                found.lookups[(f.rel_path, service)] = (hasheous.SKIPPED, skipped)
                continue
            try:
                answer = hasheous.lookup(
                    self.settings,
                    conn,
                    hashes,
                    where,
                    self.lookup_post,
                    refresh=refresh,
                )
            except hasheous.LookupError_ as exc:
                found.lookups[(f.rel_path, service)] = (hasheous.ERROR, str(exc))
                notes.append(f"online lookups stopped: {exc}")
                break
            found.lookups[(f.rel_path, service)] = (answer.status, answer.detail)
            if answer.status == hasheous.FOUND and answer.game_name:
                found.identify(f.rel_path, {answer.game_name}, METHOD_HASHEOUS)
            elif answer.known_as:
                found.known_as[f.rel_path] = list(answer.known_as)
        return notes

    def _duplicates(self, root: Path, platform: str, files, found: "Found", progress) -> None:
        """Identification step 2: an unmatched file byte-identical to an identified one is
        a version of that file's game. Also hashes identified files that may be identical
        copies of each other (same game, same payload size), for the 1G1R table.
        """
        rom_extensions = {
            e.lower() for e in self.settings.platforms.profiles[platform].rom_extensions
        }
        roms_inside: dict[str, list[archives.Member]] = {}
        for rel, member in found.members:
            if PurePosixPath(member.name).suffix.lower().lstrip(".") in rom_extensions:
                roms_inside.setdefault(rel, []).append(member)

        def payload_size(f: InventoryFile) -> int | None:
            if f.kind == "rom" and f.rel_path.lower().endswith(CHD_SUFFIX):
                identity = chd_identity(root / f.rel_path)
                return identity[0] if identity else None
            if f.kind == "rom" and f.rel_path.lower().endswith(RVZ_SUFFIX):
                # Not a size: a key equal only for the same disc of the same game.
                return rvz_identity(root / f.rel_path)
            if f.kind == "rom" and f.rel_path.lower().endswith(self._wua_suffix):
                # The disc's, from the Wii U list (None without a row: never compared).
                disc = found.discs.get(f.rel_path)
                return disc.size if disc else None
            if f.kind == "rom":
                return f.size
            # Only zips are read for their data here (hashing.payloads); 7z is not compared.
            inside = roms_inside.get(f.rel_path, [])
            readable = f.kind == "archive" and f.rel_path.lower().endswith(ZIP_SUFFIX)
            return inside[0].size if readable and len(inside) == 1 else None

        games: dict[str, set[str]] = {}
        for rel, game, *_ in found.identities:
            games.setdefault(rel, set()).add(game)
        sized = [(f, payload_size(f)) for f in files if f.kind in ("rom", "archive")]
        sized = [(f, size) for f, size in sized if size is not None]
        identified = [(f, size) for f, size in sized if f.rel_path in games]
        unmatched = [(f, size) for f, size in sized if f.rel_path not in games]
        identified_sizes = {size for _, size in identified}
        unmatched_sizes = {size for _, size in unmatched}
        per_game = Counter((game, size) for f, size in identified for game in games[f.rel_path])
        wanted = [
            (f, size)
            for f, size in identified
            if size in unmatched_sizes or any(per_game[(g, size)] > 1 for g in games[f.rel_path])
        ] + [(f, size) for f, size in unmatched if size in identified_sizes]
        # Identical copies have equal sizes, then equal first bytes (the probe), then equal
        # SHA1s: only files whose size and probe are shared are read whole.
        probe = step("probe", sorted(rom_extensions), self.settings.hashing.probe_bytes)
        keys: dict[str, tuple] = {}
        for f, size in progress.each("Comparing the start of possible duplicates", wanted):
            if f.rel_path.lower().endswith((CHD_SUFFIX, RVZ_SUFFIX)):
                # Their key names the disc already (a CHD's is its header's SHA1).
                keys[f.rel_path] = (size, "")
                continue
            if f.rel_path.lower().endswith(self._wua_suffix):
                # The listed disc's SHA-1 decides already.
                keys[f.rel_path] = (size, found.discs[f.rel_path].sha1)
                continue
            start = found.cache.get(
                f, probe, lambda f=f: probe_sha1(self.settings, root / f.rel_path, rom_extensions)
            )
            if start is not None:
                keys[f.rel_path] = (size, start)
        shared = Counter(keys.values())
        alike = [(f, size) for f, size in wanted if shared[keys.get(f.rel_path)] > 1]
        self._hash(
            platform,
            root,
            [f for f, _ in alike if not f.rel_path.lower().endswith(CHD_SUFFIX)],
            found,
            progress,
            "Hashing possible duplicates",
        )
        for f, size in progress.each("Looking for duplicates", alike):
            if f.rel_path.lower().endswith(CHD_SUFFIX):
                identity = chd_identity(root / f.rel_path)
                sha1 = identity[1] if identity else None
            else:
                hashes = self._content_hashes(platform, root, f, found)
                full = [h for h in hashes if h.variant == hashing.FULL]
                sha1 = full[0].sha1 if payload_count(hashes) == 1 and full else None
            if sha1 is not None:
                # An RVZ's key starts with the disc's size, which is what is stored.
                stored = int(size.split(":")[0]) if isinstance(size, str) else size
                found.payloads[f.rel_path] = (stored, sha1)
        originals: dict[str, str] = {}
        for f, _ in sorted(identified, key=lambda pair: pair[0].rel_path):
            if f.rel_path in found.payloads:
                originals.setdefault(found.payloads[f.rel_path][1], f.rel_path)
        for f, _ in unmatched:
            original = originals.get(found.payloads.get(f.rel_path, (None, None))[1])
            if original is not None:
                found.identify(
                    f.rel_path,
                    games[original],
                    METHOD_DUPLICATE,
                    dat=found.dat_of.get(original, NO_DAT),
                )

    @staticmethod
    def _record_dat(conn, label: str, version: sqlite3.Row | None) -> None:
        """The first DAT of the order the scan ran with (a later change asks for a scan)."""
        if version is not None:
            conn.execute(
                "UPDATE scan SET dat_sha1 = ? WHERE folder_label = ? AND status = 'running'",
                (version["sha1"], label),
            )

    def _title_ids(
        self,
        root: Path,
        files,
        found: "Found",
        progress,
        names: list[dict] | None = None,
        contents: dict | None = None,
    ) -> None:
        """Switch: every file with a title ID (read inside it) is identified by it; the
        identity's name carries the ID, which matching groups by. With the user's prod.keys,
        an NSP without a cnmt.xml gets its version from the encrypted content metadata, and
        every one its shown version. The name is the first titledb file's (in the order)
        listing the title ID, an update's its base game's; without one, the file name. With
        titledb's content lists, a file whose version is read gets its content archives'
        names compared with the list for that version."""
        config = self.settings.title_ids
        if config is None:
            return
        keys = nca.load_keys(self.settings)
        name = step("title", config, self.settings.nca, nca.keys_fingerprint(self.settings))

        def read(f: InventoryFile) -> list | None:
            path = root / f.rel_path
            title = titles.read_title(path, PurePosixPath(f.rel_path).name, config)
            if keys is None or not titles.is_pfs0(path, config):
                return None if title is None else [title.title_id, title.version, title.name]
            if title is None or title.version is None:
                meta = nca.read_meta(path, keys, self.settings.nca, config)
                if meta is not None:
                    stem = PurePosixPath(f.rel_path).stem
                    title = titles.Title(meta[0], meta[1], title.name if title else stem)
            if title is None:
                return None
            display = nca.read_display_version(path, keys, self.settings.nca, config)
            return [title.title_id, title.version, title.name, display]

        for f in progress.each("Reading title IDs", files):
            if f.kind not in ("rom", "archive"):
                continue
            value = found.cache.get(f, name, lambda f=f: read(f))
            title = None if value is None else titles.Title(*value)
            if title is None:
                continue
            ids = [titles.hex_id(title.title_id, config)]
            if title.role(config) == titles.UPDATE:
                ids.append(titles.hex_id(title.app_id(config), config))
            known = titledb.lookup(names or [], *ids)
            if known is not None:
                title = replace(title, name=known.name)
            found.identify(
                f.rel_path,
                {titles.identity_name(title, config)},
                METHOD_TITLE_ID,
                dat=known.sha1 if known is not None else NO_DAT,
            )
            listed = (contents or {}).get(titles.hex_id(title.title_id, config), {})
            if title.version is not None and str(title.version) in listed:
                path = root / f.rel_path
                ids = found.cache.get(
                    f, step("content-ids", config), lambda p=path: titles.content_ids(p, config)
                )
                if ids is not None:
                    found.content_checks[f.rel_path] = titledb.check(
                        listed[str(title.version)], ids
                    )

    def _suggest(
        self, dat_of_name, dats: list[Dat], unmatched: list[InventoryFile], found: "Found", progress
    ) -> None:
        """Every DAT's names that look like the file's, closest first."""
        config = self.settings.fuzzy
        names = list(dat_of_name)
        by_serial: dict[str, list[str]] = {}
        for dat in dats:
            for g in dat.games:
                if g.serial and g.name not in by_serial.get(g.serial.upper(), []):
                    by_serial.setdefault(g.serial.upper(), []).append(g.name)
        for f in progress.each("Suggesting names", unmatched):
            best = fuzzy.suggestions(config, f.rel_path, names)
            card = found.cards.get(f.rel_path)
            code = card[0].product_code.upper() if card else ""
            if by_serial.get(code):
                # The card's own product code (an encrypted image never has the DAT's hash):
                # the entries with that serial first, ordered by how well the name fits.
                fits = dict(best)
                same = sorted(by_serial[code], key=lambda n: (-fits.get(n, 0), n))
                found.suggestions[f.rel_path] = [
                    *[(n, SERIAL_SCORE) for n in same],
                    *[b for b in best if b[0] not in same],
                ][: config.max_suggestions]
                # A product code is not a checksum, and revisions share it: never auto-matched.
                continue
            known = found.known_as.get(f.rel_path, [])
            if known:
                # What another database calls the data is a better hint than the file name.
                scores = dict(best)
                for hint in known:
                    for name, score in fuzzy.suggestions(config, fuzzy.bare_title(hint), names):
                        scores[name] = max(score, scores.get(name, 0))
                best = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
                best = best[: config.max_suggestions]
            found.suggestions[f.rel_path] = best
            threshold = config.auto_match_threshold
            single = payload_count(found.hashes.get(f.rel_path, [])) <= 1
            if best and single and threshold is not None and best[0][1] >= threshold:
                found.identify(
                    f.rel_path,
                    {best[0][0]},
                    METHOD_FUZZY,
                    best[0][1],
                    dat=dat_of_name.get(best[0][0], NO_DAT),
                )

    def _apply_manual(self, conn, label, files, found: "Found", dat_of_name) -> None:
        present = {f.rel_path for f in files}
        for rel_path, game in conn.execute(
            "SELECT rel_path, game_name FROM manual_identity WHERE folder_label = ?", (label,)
        ):
            if rel_path in present:
                found.forget(rel_path)
                found.identify(rel_path, {game}, METHOD_MANUAL, dat=dat_of_name.get(game, NO_DAT))

    def _members(
        self, root: Path, files: list[InventoryFile], progress: Progress, cache: FileCache
    ):
        members: list[tuple[str, archives.Member]] = []
        problems: list[tuple[str, str]] = []
        in_archives = [f for f in files if f.kind == "archive"]

        def read(f: InventoryFile) -> dict:
            try:
                listed = archives.list_members(self.settings, root / f.rel_path, self.seven_zip)
            except archives.ArchiveError as exc:
                return {"error": str(exc)}
            return {"members": [[m.name, m.size, m.crc32] for m in listed]}

        for f in progress.each("Reading archives", in_archives):
            # Renamed when the listing changes (B11: 7z folders), so no old one is reused.
            value = cache.get(f, "archive-members", lambda f=f: read(f))
            if "error" in value:
                problems.append((f.rel_path, value["error"]))
                continue
            members += [(f.rel_path, archives.Member(*m)) for m in value["members"]]
        return members, problems

    def _store_inventory(self, conn, label, files, found: "Found") -> int:
        """The folder's files and what a check read. A file unchanged since the last run keeps
        its identification; a changed, new or vanished one loses it (the cascade). Returns how
        many ROM files (and archives) are new, changed or gone."""
        listed = {f.rel_path: (f.size, f.mtime_ns, f.kind) for f in files}
        # Taking the write lock first: a transaction that reads before it writes cannot wait
        # for another scan's write and fails with "database is locked".
        conn.execute("BEGIN IMMEDIATE")
        try:
            stored = conn.execute(
                "SELECT rel_path, size, mtime_ns, kind FROM folder_file "
                "WHERE folder_label = ? AND place = 'folder'",
                (label,),
            ).fetchall()
            kept = {
                r["rel_path"]
                for r in stored
                if listed.get(r["rel_path"]) == (r["size"], r["mtime_ns"], r["kind"])
            }
            # Files an apply moved to discarded/ keep their rows (and identities) so the table
            # still shows them; one that is back in the folder is scanned afresh instead.
            conn.executemany(
                "DELETE FROM folder_file WHERE folder_label = ? AND rel_path = ? "
                "AND place = 'folder'",
                [(label, r["rel_path"]) for r in stored if r["rel_path"] not in kept],
            )
            conn.executemany(
                "DELETE FROM folder_file WHERE folder_label = ? AND rel_path = ? "
                "AND place != 'folder'",
                [(label, rel) for rel in listed],
            )
            conn.executemany(
                "INSERT INTO folder_file (folder_label, rel_path, size, mtime_ns, kind) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (label, f.rel_path, f.size, f.mtime_ns, f.kind)
                    for f in files
                    if f.rel_path not in kept
                ],
            )
            for table in INVENTORY_TABLES:
                conn.executemany(
                    f"DELETE FROM {table} WHERE folder_label = ? AND rel_path = ?",
                    [(label, rel) for rel in kept],
                )
            conn.executemany(
                "INSERT OR IGNORE INTO archive_member VALUES (?, ?, ?, ?, ?)",
                [(label, rel, m.name, m.size, m.crc32) for rel, m in found.members],
            )
            conn.executemany(
                "INSERT INTO archive_problem VALUES (?, ?, ?)",
                [(label, rel, message) for rel, message in found.problems],
            )
            conn.executemany(
                "INSERT INTO card_info VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        label,
                        rel,
                        info.image_size,
                        info.data_size,
                        info.encrypted,
                        info.seed,
                        info.product_code,
                        info.program_id,
                    )
                    for rel, (info, _) in found.cards.items()
                ],
            )
            conn.executemany(
                "INSERT INTO file_note VALUES (?, ?, ?)",
                [
                    (label, rel, note)
                    for rel, (info, _) in found.cards.items()
                    for note in info.notes()
                ],
            )
            conn.executemany(
                "INSERT INTO byte_order VALUES (?, ?, ?)",
                [(label, rel, word) for rel, word in found.byte_orders.items()],
            )
            conn.execute("COMMIT")
        except sqlite3.Error:
            conn.execute("ROLLBACK")
            raise
        roms = ("rom", "archive")
        new = {f.rel_path for f in files if f.kind in roms and f.rel_path not in kept}
        gone = {r["rel_path"] for r in stored if r["kind"] in roms and r["rel_path"] not in listed}
        return len(new | gone)

    def _store_identity(self, conn, label, files, found: "Found") -> None:
        """What identification found for `files` (those with nothing left to convert),
        replacing what an earlier scan found for them. Other files keep theirs, though the
        hashes read from them are stored too: they describe the bytes, whoever asked."""
        rels = [(label, f.rel_path) for f in files]
        mine = {f.rel_path for f in files}
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table in IDENTIFICATION_TABLES:
                conn.executemany(
                    f"DELETE FROM {table} WHERE folder_label = ? AND rel_path = ?", rels
                )
            # Looked at: unidentified now means unmatched, no longer "not scanned yet".
            conn.executemany(
                "UPDATE folder_file SET scanned = 1 WHERE folder_label = ? AND rel_path = ? "
                "AND place = 'folder'",
                rels,
            )
            conn.executemany(
                "INSERT OR IGNORE INTO identity (folder_label, rel_path, game_name, method, "
                "dat_sha1, score) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (label, rel, game, method, dat_sha1, score)
                    for rel, game, method, score, dat_sha1 in found.identities
                    if rel in mine
                ],
            )
            conn.executemany(
                "INSERT OR REPLACE INTO content_hash VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (label, rel, h.variant, h.size, h.crc32, h.md5, h.sha1)
                    for rel, hashes in found.hashes.items()
                    for h in hashes
                ],
            )
            conn.executemany(
                "INSERT INTO lookup_result VALUES (?, ?, ?, ?, ?)",
                [
                    (label, rel, service, status, detail)
                    for (rel, service), (status, detail) in found.lookups.items()
                    if rel in mine
                ],
            )
            conn.executemany(
                "INSERT OR REPLACE INTO payload_hash VALUES (?, ?, ?, ?)",
                [(label, rel, size, sha1) for rel, (size, sha1) in found.payloads.items()],
            )
            conn.executemany(
                "INSERT INTO content_check VALUES (?, ?, ?)",
                [(label, rel, note) for rel, note in found.content_checks.items() if rel in mine],
            )
            conn.executemany(
                "INSERT INTO suggestion VALUES (?, ?, ?, ?)",
                [
                    (label, rel, game, score)
                    for rel, best in found.suggestions.items()
                    if rel in mine
                    for game, score in best
                ],
            )
            conn.execute("COMMIT")
        except sqlite3.Error:
            conn.execute("ROLLBACK")
            raise


def _without_other_roms(
    settings: Settings, platform: str, root: Path, dat: Dat, by_path, found: "Found"
) -> dict[str, set[str]]:
    """igir's matches with excess files allowed, less any archive holding a ROM file (a
    platform extension) that is not one of the game's, or whose CRC32 is not listed."""
    rom_extensions = {e.lower() for e in settings.platforms.profiles[platform].rom_extensions}
    crcs = {g.name: {(r.crc or "").lower() for r in g.roms} - {""} for g in dat.games}
    roms_in: dict[str, list[str | None]] = {}
    for rel, member in found.members:
        if PurePosixPath(member.name).suffix.lower().lstrip(".") in rom_extensions:
            roms_in.setdefault(str(root / rel), []).append(member.crc32)
    return {
        path: {
            game
            for game in games
            if all(
                crc is not None and crc.lower() in crcs.get(game, set())
                for crc in roms_in.get(path, [])
            )
        }
        for path, games in by_path.items()
    }


@dataclass
class Found:
    """What a scan learned about a folder's files, stored together at the end."""

    members: list[tuple[str, archives.Member]]
    problems: list[tuple[str, str]]
    # (rel_path, game_name, method, score, the DAT's sha1 or NO_DAT)
    identities: list[tuple[str, str, str, float, str]] = field(default_factory=list)
    # rel_path -> the method that identified it first
    identified: dict[str, str] = field(default_factory=dict)
    # rel_path -> the DAT that identified it (NO_DAT: an online lookup or a title ID)
    dat_of: dict[str, str] = field(default_factory=dict)
    hashes: dict[str, list[ContentHash]] = field(default_factory=dict)
    # (rel_path, service) -> (status, detail)
    lookups: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)
    # rel_path -> names Hasheous's other sources give the data that no DAT lists: hints for
    # the suggestions
    known_as: dict[str, list[str]] = field(default_factory=dict)
    suggestions: dict[str, list[tuple[str, float]]] = field(default_factory=dict)
    # rel_path -> (payload size, payload SHA1), where a duplicate was possible
    payloads: dict[str, tuple[int, str]] = field(default_factory=dict)
    # rel_path -> word length to reverse for the native byte order (swapped dumps only)
    byte_orders: dict[str, int] = field(default_factory=dict)
    # rel_path -> (cards.CardInfo, zip member or None), for card images (3DS)
    cards: dict[str, tuple] = field(default_factory=dict)
    # rel_path -> whether its content archives are the ones titledb lists (title IDs)
    content_checks: dict[str, str] = field(default_factory=dict)
    # rel_path -> the disc checksums its conversion recorded (Wii U .wua)
    discs: dict[str, ContentHash] = field(default_factory=dict)
    # What earlier scans read from unchanged files; this scan's reads are added to it.
    cache: FileCache = field(default_factory=lambda: FileCache(None, ""))

    def identify(self, rel_path, games, method, score=CHECKSUM_SCORE, dat=NO_DAT) -> None:
        for game in sorted(games):
            self.identities.append((rel_path, game, method, score, dat))
            self.identified.setdefault(rel_path, method)
            self.dat_of.setdefault(rel_path, dat)

    def forget(self, rel_path: str) -> None:
        self.identities = [i for i in self.identities if i[0] != rel_path]
        self.identified.pop(rel_path, None)
        self.dat_of.pop(rel_path, None)


def fail_interrupted(conn: sqlite3.Connection) -> None:
    """Scans still 'running' at start-up were cut off by a restart."""
    conn.execute(
        "UPDATE scan SET status = 'failed', message = 'interrupted by a restart', "
        "finished_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE status = 'running'"
    )


def latest_scan(
    conn: sqlite3.Connection, label: str, kind: str | None = None
) -> sqlite3.Row | None:
    """The folder's latest run, or its latest of one kind (CHECK or IDENTIFY)."""
    if kind is None:
        return conn.execute(
            "SELECT * FROM scan WHERE folder_label = ? ORDER BY id DESC LIMIT 1", (label,)
        ).fetchone()
    return conn.execute(
        "SELECT * FROM scan WHERE folder_label = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (label, kind),
    ).fetchone()


def scan_dict(row: sqlite3.Row | None) -> dict | None:
    """A scan row for the API, with `commands` as a list of {command, output} (empty when it
    ran none); `output` is lines of [text, style] runs (a line kept as plain text by an
    earlier version becomes one plain run)."""
    if row is None:
        return None
    commands = json.loads(row["commands"] or "[]")
    for entry in commands:
        entry["output"] = [
            [[line, ""]] if isinstance(line, str) else line for line in entry["output"]
        ]
    return {**dict(row), "commands": commands}


def folder_bytes(conn: sqlite3.Connection, label: str) -> int:
    """Every file in the folder, as last scanned (ROMs, frontend files, the rest)."""
    return conn.execute(
        "SELECT COALESCE(SUM(size), 0) FROM folder_file "
        "WHERE folder_label = ? AND place = 'folder'",
        (label,),
    ).fetchone()[0]


def folder_summary(
    conn: sqlite3.Connection, label: str, parts=frozenset(), waiting=frozenset()
) -> dict:
    """The folder's counts. `waiting`: files a conversion is proposed for; with the cue
    sheets and tracks (`parts`) they wait for conversion, neither identified nor unmatched."""
    counts = {
        row["kind"]: row["n"]
        for row in conn.execute(
            "SELECT kind, COUNT(*) AS n FROM folder_file WHERE folder_label = ? "
            "AND place = 'folder' GROUP BY kind",
            (label,),
        )
    }
    roms = rom_paths(conn, label)
    held = {r for r in roms if r in waiting or _part(r, parts)}
    methods: dict[str, int] = {}
    known = set()
    for rel, method in conn.execute(
        "SELECT DISTINCT i.rel_path, i.method FROM identity i JOIN folder_file f "
        "USING (folder_label, rel_path) WHERE i.folder_label = ? AND f.place = 'folder'",
        (label,),
    ):
        if rel in held:
            continue
        if rel not in known:
            methods[method] = methods.get(method, 0) + 1
        known.add(rel)
    size = folder_bytes(conn, label)
    unscanned = len(unscanned_files(conn, label, parts, waiting))
    return {
        "counts": counts,
        "roms": len(roms),
        # Every file in the folder, as last scanned (ROMs, frontend files, the rest).
        "bytes": size,
        "identified": len(known),
        "unmatched": len(roms) - len(known) - len(held) - unscanned,
        # Listed (by Check files, or new since the last scan) but not looked at by a Scan.
        "unscanned": unscanned,
        # Waiting for a conversion (cue sheets and tracks included): identified once converted.
        "waiting": len(held),
        "methods": methods,
    }


def _part(rel_path: str, parts) -> bool:
    return PurePosixPath(rel_path).suffix.lower().lstrip(".") in parts


def rom_paths(conn: sqlite3.Connection, label: str) -> list[str]:
    """The ROM files in the folder (what folder_summary counts as roms)."""
    return [
        row["rel_path"]
        for row in conn.execute(
            "SELECT rel_path FROM folder_file WHERE folder_label = ? "
            "AND kind IN ('rom', 'archive') AND place = 'folder'",
            (label,),
        )
    ]


def unmatched_files(
    conn: sqlite3.Connection, label: str, parts=frozenset(), waiting=frozenset()
) -> list[sqlite3.Row]:
    """Unidentified ROM files; parts of a game (cue sheets, tracks) and files a conversion
    is proposed for (`waiting`) wait for conversion instead."""
    return [r for r in _unidentified(conn, label, parts, waiting) if r["scanned"]]


def unscanned_files(
    conn: sqlite3.Connection, label: str, parts=frozenset(), waiting=frozenset()
) -> list[sqlite3.Row]:
    """Unidentified ROM files no Scan has looked at yet (listed by Check files, new or changed
    since the last scan, or a conversion's output): not unmatched, not scanned yet."""
    return [r for r in _unidentified(conn, label, parts, waiting) if not r["scanned"]]


def _unidentified(conn, label, parts, waiting) -> list[sqlite3.Row]:
    found = conn.execute(
        """SELECT f.* FROM folder_file f
           WHERE f.folder_label = ? AND f.kind IN ('rom', 'archive') AND f.place = 'folder'
             AND NOT EXISTS (SELECT 1 FROM identity i
                             WHERE i.folder_label = f.folder_label AND i.rel_path = f.rel_path)
           ORDER BY f.rel_path""",
        (label,),
    ).fetchall()
    return [r for r in found if not _part(r["rel_path"], parts) and r["rel_path"] not in waiting]


def other_files(conn: sqlite3.Connection, label: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM folder_file WHERE folder_label = ? AND kind IN ('other', 'ignored') "
        "AND place = 'folder' "
        "ORDER BY kind, rel_path",
        (label,),
    ).fetchall()


def unsupported_files(
    conn: sqlite3.Connection, label: str, rom_extensions: list[str], romsets: bool
) -> list[dict]:
    """Files the app leaves alone because they are not in a format the platform supports:
    an unknown extension, or an archive with no supported ROM inside (an arcade romset's
    chips have no fixed extensions, so romsets are not looked into)."""
    exts = {e.lower() for e in rom_extensions}
    inside: dict[str, set[str]] = {}
    for rel, member in conn.execute(
        "SELECT rel_path, member FROM archive_member WHERE folder_label = ?", (label,)
    ):
        inside.setdefault(rel, set()).add(PurePosixPath(member).suffix.lower().lstrip("."))
    result = []
    for row in conn.execute(
        "SELECT rel_path, size, kind FROM folder_file WHERE folder_label = ? "
        "AND kind IN ('other', 'archive') AND place = 'folder' ORDER BY rel_path",
        (label,),
    ):
        rel = row["rel_path"]
        if row["kind"] == "other":
            ext = PurePosixPath(rel).suffix.lower().lstrip(".")
            reason = f".{ext} is not a supported format" if ext else "no file extension"
        elif not romsets and rel in inside and not inside[rel] & exts:
            found = ", ".join(f".{e}" if e else "no extension" for e in sorted(inside[rel]))
            reason = f"no supported ROM inside (it holds {found})"
        else:
            continue
        result.append({"rel_path": rel, "size": row["size"], "reason": reason})
    return result
