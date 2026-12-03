"""Carrying out one conversion step: write the output beside the source, prove it holds the
same ROM, then give it its name without ever replacing a file (design §4).

Wrap: the ROM goes into a new zip as its only member; the zip is re-read and its member's
name, size and CRC32 must equal the ROM's. Unwrap: the archive's ROM member is extracted;
its size and CRC32 must equal what the scan listed. Byteswap: the ROM is written in the
native byte order (bare or zipped), read back and swapped again, and must equal the original.
Wii U: the disc (a .wux, unzipped first when it comes zipped) is hashed whole, decrypted into
Cemu's title folder, packed as a .wua with ZArchive, and the .wua extracted again must give
back every folder and file. Either way the source is left as it was: moving or deleting it is
the journal's next step.
"""

import hashlib
import os
import shutil
import subprocess
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from g1r import (
    archives,
    cards,
    conversion,
    cso,
    decrypt,
    disc_keys,
    discs,
    hashing,
    moves,
    stopping,
    switch_package,
    wiiu,
)
from g1r.config import Settings

CRC_FORMAT = "08x"
# Inside a disc conversion's work directory: the files unpacked or decoded for chdman.
UNPACKED = "source"
# Inside a Wii U conversion's: the folder ZArchive packs (holding only the title folder), and
# the one the .wua is extracted to for the check.
TITLE = "title"
BACK = "back"

# Writes one archive member's bytes to a new file: (settings, archive, member, output).
Extractor = Callable[[Settings, Path, str, Path], None]
# Unpacks a whole archive into an empty directory: (settings, archive, directory).
Unpacker = Callable[[Settings, Path, Path], None]


def crc_and_size(chunk_bytes: int, path: Path) -> tuple[str, int]:
    crc, size = 0, 0
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_bytes):
            stopping.check()
            crc = zlib.crc32(chunk, crc)
            size += len(chunk)
    return format(crc, CRC_FORMAT), size


def _fsync(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def extract_member(settings: Settings, archive: Path, member: str, output: Path) -> None:
    """Extract one member to `output`, which must not exist yet. Raises MoveError."""
    if archive.suffix.lower() == conversion.ZIP_SUFFIX:
        try:
            with zipfile.ZipFile(archive) as z, z.open(member) as src, output.open("xb") as dst:
                shutil.copyfileobj(src, dst, settings.apply.copy_chunk_bytes)
        except (zipfile.BadZipFile, KeyError) as exc:
            raise moves.MoveError(f"cannot extract {member} from {archive}: {exc}") from exc
        return
    command = [settings.archives.seven_zip_binary, "e", "-so", "-spd", "--", str(archive), member]
    try:
        with output.open("xb") as dst:
            result = stopping.run(
                command,
                settings.apply.extract_timeout_seconds,
                stdout=dst,
                stderr=subprocess.PIPE,
                text=True,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise moves.MoveError(f"7-Zip could not extract {member}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        raise moves.MoveError(detail[-1] if detail else f"7-Zip exited with {result.returncode}")


def unpack_archive(settings: Settings, archive: Path, directory: Path) -> None:
    """Every member of the archive into `directory`, in one 7-Zip run. Raises MoveError."""
    config = settings.apply
    timeout = config.extract_timeout_seconds + (
        archive.stat().st_size / config.extract_min_bytes_per_second
    )
    command = [
        settings.archives.seven_zip_binary,
        "x",
        "-y",
        f"-o{directory}",
        "--",
        str(archive),
    ]
    try:
        result = stopping.run(
            command,
            timeout,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise moves.MoveError(f"7-Zip could not unpack {archive.name}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        raise moves.MoveError(detail[-1] if detail else f"7-Zip exited with {result.returncode}")


def _padded_warning(pads: dict[Path, int]) -> str:
    """What the run says about padded tracks; the user removes the CHD if that will not do."""
    return "; ".join(
        f"{track.name} padded with {zeros} zero bytes to a whole CD sector"
        for track, zeros in pads.items()
    )


def _stoppable(done: int, total: int) -> None:
    """A progress callback that stops the step when the run is being stopped."""
    stopping.check()


def _drop_unpacked(work: Path) -> None:
    """Remove what was unpacked for the conversion as soon as the output is written."""
    shutil.rmtree(work / UNPACKED, ignore_errors=True)


@dataclass(frozen=True)
class Swapped:
    """What a byteswap pass read: the SHA1 of the source and of the swapped data, the
    source's CRC32 and size, and any trailing bytes short of a word."""

    sha1: str
    swapped_sha1: str
    crc32: str
    size: int
    rest: bytes


@dataclass(frozen=True)
class Converted:
    """A conversion's output: its stat, what the run reports about it ("" for nothing), and
    for a Wii U disc the checksums of the disc it was made from (recorded with it)."""

    stat: os.stat_result
    warning: str = ""
    disc: wiiu.DiscDigests | None = None


class Converter:
    def __init__(
        self,
        settings: Settings,
        extract: Extractor = extract_member,
        unpack: Unpacker = unpack_archive,
        seven_zip: archives.SevenZipRunner = archives.run_seven_zip,
    ):
        self.settings = settings
        self.config = settings.apply
        self.extract = extract
        self.unpack = unpack
        self.seven_zip = seven_zip

    def __call__(self, step) -> Converted:
        """Write `step.destination` from `step.source` (a journal.Move); return its stat and
        any warning."""
        if os.path.lexists(step.destination):
            raise moves.MoveError(f"{step.destination} already exists")
        temp = moves.temp_path(self.config, step.destination)
        warning = ""
        disc = None
        try:
            if step.recipe in (conversion.RECIPE_DISC, conversion.RECIPE_ARCHIVE_DISC):
                warning = self._disc(step, temp)
            elif step.recipe == conversion.RECIPE_BYTESWAP:
                self._byteswap(step, temp)
            elif step.recipe == conversion.RECIPE_DECRYPT:
                self._decrypt(step, temp)
            elif step.recipe == conversion.RECIPE_REPACK:
                self._repack(step, temp)
            elif step.recipe == conversion.RECIPE_NSP:
                self._nsp(step, temp)
            elif step.recipe == conversion.RECIPE_WIIU:
                disc = self._wiiu(step, temp)
            elif step.member is None:
                self._wrap(step.source, temp)
            else:
                self._unwrap(step, temp)
            _fsync(temp)
            moves.place(temp, step.destination)
        except FileExistsError as exc:
            raise moves.MoveError(f"{temp} already exists") from exc
        except OSError as exc:
            temp.unlink(missing_ok=True)
            raise moves.MoveError(f"converting {step.source} failed: {exc.strerror}") from exc
        except moves.MoveError:
            temp.unlink(missing_ok=True)
            raise
        moves.fsync_dir(step.destination.parent)
        return Converted(step.destination.stat(), warning, disc)

    def _wrap(self, source: Path, temp: Path) -> None:
        crc, size = crc_and_size(self.config.copy_chunk_bytes, source)
        with zipfile.ZipFile(
            temp,
            "x",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=self.config.zip_compress_level,
            strict_timestamps=False,
        ) as z:
            z.write(source, arcname=source.name)
        try:
            with zipfile.ZipFile(temp) as z:
                infos = z.infolist()
                bad = z.testzip()
        except zipfile.BadZipFile as exc:
            raise moves.MoveError(f"the new zip of {source} is unreadable: {exc}") from exc
        if (
            len(infos) != 1
            or infos[0].filename != source.name
            or infos[0].file_size != size
            or format(infos[0].CRC, CRC_FORMAT) != crc
            or bad is not None
        ):
            raise moves.MoveError(f"the new zip of {source} does not hold the same data")

    def _repack(self, step, temp: Path) -> None:
        """Unpack the whole archive to a work folder, zip every file in it, and check the zip
        against the archive's own listing: the same members, sizes and CRC32s."""
        work = moves.work_path(self.config, step.destination)
        try:
            work.mkdir()
        except FileExistsError as exc:
            raise moves.MoveError(f"{work} already exists (left by an interrupted run?)") from exc
        try:
            try:
                listed = archives.list_members(self.settings, step.source, self.seven_zip)
            except archives.ArchiveError as exc:
                raise moves.MoveError(str(exc)) from exc
            unpacked = work / UNPACKED
            unpacked.mkdir()
            self.unpack(self.settings, step.source, unpacked)
            with zipfile.ZipFile(
                temp,
                "x",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=self.config.zip_compress_level,
                strict_timestamps=False,
            ) as z:
                for path in sorted(unpacked.rglob("*")):
                    stopping.check()
                    name = path.relative_to(unpacked).as_posix()
                    if path.is_symlink():
                        raise moves.MoveError(f"{step.source.name} holds a link ({name})")
                    if path.is_dir():
                        if not any(path.iterdir()):
                            z.writestr(f"{name}/", b"")
                        continue
                    z.write(path, arcname=name)
            _drop_unpacked(work)
            try:
                with zipfile.ZipFile(temp) as z:
                    written = [
                        (i.filename, i.file_size, format(i.CRC, CRC_FORMAT))
                        for i in z.infolist()
                        if not i.is_dir()
                    ]
                    bad = z.testzip()
            except zipfile.BadZipFile as exc:
                raise moves.MoveError(f"the new zip of {step.source.name} is unreadable") from exc
            expected = sorted((m.name, m.size, m.crc32) for m in listed)
            if bad is not None or sorted(written) != expected:
                raise moves.MoveError(
                    f"the new zip of {step.source.name} does not hold the same files"
                )
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _byteswap(self, step, temp: Path) -> None:
        """Write the ROM in the native byte order; reading the result back and swapping it
        again must give the original's SHA1. Both passes stream, a chunk at a time."""
        word = step.word_bytes
        if not word:
            raise moves.MoveError(f"{step.source.name} is not a whole number of {word}-byte words")
        size = step.member_size if step.member is not None else step.source.stat().st_size
        try:
            with cards.open_payload(step.source, step.member) as source:
                if step.output_member is None:
                    with temp.open("xb") as out:
                        read = self._swap_copy(source, out, word)
                else:
                    now = datetime.now()
                    entry = zipfile.ZipInfo(
                        step.output_member,
                        (now.year, now.month, now.day, now.hour, now.minute, now.second),
                    )
                    entry.compress_type = zipfile.ZIP_DEFLATED
                    entry.compress_level = self.config.zip_compress_level
                    entry.file_size = size or 0
                    with (
                        zipfile.ZipFile(temp, "x", strict_timestamps=False) as z,
                        z.open(entry, "w") as out,
                    ):
                        read = self._swap_copy(source, out, word)
        except (zipfile.BadZipFile, KeyError) as exc:
            raise moves.MoveError(f"cannot read {step.member} from {step.source}") from exc
        if step.member is not None and (read.crc32, read.size) != (
            (step.member_crc32 or "").lower(),
            step.member_size,
        ):
            raise moves.MoveError(f"{step.member} is not the data the scan listed")
        if read.rest:
            raise moves.MoveError(f"{step.source.name} is not a whole number of {word}-byte words")
        try:
            if step.output_member is None:
                with temp.open("rb") as back:
                    again = self._swap_copy(back, None, word)
            else:
                with zipfile.ZipFile(temp) as z:
                    if z.namelist() != [step.output_member]:
                        raise moves.MoveError(f"the new file for {step.source.name} is unreadable")
                    with z.open(step.output_member) as back:
                        again = self._swap_copy(back, None, word)
        except (zipfile.BadZipFile, KeyError) as exc:
            raise moves.MoveError(f"the new file for {step.source.name} is unreadable") from exc
        if again.rest or again.swapped_sha1 != read.sha1:
            raise moves.MoveError(f"the rewritten {step.source.name} does not hold the same ROM")

    def _swap_copy(self, source, out, word: int) -> Swapped:
        """Stream `source` into `out` (None: nowhere) with each `word`-byte word reversed."""
        sha1 = hashlib.sha1(usedforsecurity=False)
        swapped_sha1 = hashlib.sha1(usedforsecurity=False)
        crc, size, rest = 0, 0, b""
        while block := source.read(self.config.copy_chunk_bytes):
            stopping.check()
            sha1.update(block)
            crc = zlib.crc32(block, crc)
            size += len(block)
            data = rest + block
            whole = len(data) - len(data) % word
            swapped = hashing.swap_words(data[:whole], word)
            swapped_sha1.update(swapped)
            if out is not None:
                out.write(swapped)
            rest = data[whole:]
        return Swapped(
            sha1.hexdigest(), swapped_sha1.hexdigest(), format(crc, CRC_FORMAT), size, rest
        )

    def _decrypt(self, step, temp: Path) -> None:
        """Decrypt the card image with the user's keys (from an archive: its one ROM, unpacked
        to a work folder first and checked against the listing); the result must match the
        hashes its partitions carry (`cards.prove_decrypted`)."""
        source = step.source
        work = moves.work_path(self.config, step.destination)
        try:
            if step.member is not None:
                try:
                    work.mkdir()
                except FileExistsError as exc:
                    raise moves.MoveError(
                        f"{work} already exists (left by an interrupted run?)"
                    ) from exc
                source = work / UNPACKED / PurePosixPath(step.member).name
                source.parent.mkdir()
                self.extract(self.settings, step.source, step.member, source)
                listed = ((step.member_crc32 or "").lower(), step.member_size)
                if crc_and_size(self.config.copy_chunk_bytes, source) != listed:
                    raise moves.MoveError(f"{step.member} did not extract as the archive lists it")
            config = self.settings.card_images.get(step.card_image or "")
            if config is None:
                raise moves.MoveError(f"no card image format to check {step.source.name} with")
            try:
                decrypt.decrypt_cci(self.settings, config, source, temp)
            except decrypt.DecryptError as exc:
                temp.unlink(missing_ok=True)
                raise moves.MoveError(str(exc)) from exc
            _drop_unpacked(work)
            name = Path(step.member or step.source.name).name
            try:
                cards.prove_decrypted(config, temp, stopping.check)
            except cards.ProofError as exc:
                if exc.damaged:
                    unit, unit_bytes = config.proof.report_unit, config.proof.report_unit_bytes
                    if (found := self._trailing_fill(step)) and found[0] <= exc.offset:
                        fill, value = found
                        raise moves.MoveError(
                            f"{name} is cut short: from about {max(1, fill // unit_bytes)} {unit}"
                            f" to its end it holds only {value:02x} bytes where data belongs"
                            f" (likely an incomplete copy or download; {exc}); nothing was"
                            " changed"
                        ) from exc
                    raise moves.MoveError(
                        f"{name} is damaged about {max(1, exc.offset // unit_bytes)} {unit} in:"
                        f" {exc}, though the keys proved right (likely a bad dump); nothing was"
                        " changed"
                    ) from exc
                raise moves.MoveError(
                    f"the decrypted {name} is not right ({exc}): nothing was changed"
                ) from exc
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _nsp(self, step, temp: Path) -> None:
        """A Switch NSZ written as an NSP, read back to prove every NCA."""
        try:
            switch_package.build(step.source, temp, self.settings, stopping.check)
        except switch_package.PackageError as exc:
            temp.unlink(missing_ok=True)
            raise moves.MoveError(f"{step.source.name}: {exc}; nothing was changed") from exc

    def _wiiu(self, step, temp: Path) -> wiiu.DiscDigests:
        """A Wii U disc: hashed whole (its checksums are what identifies the .wua), decrypted
        into Cemu's title folder "<title ID>_v<version>", packed with ZArchive, and extracted
        again: the same folders, and every file of the same size and SHA-1. The unzipped
        .wux goes once decrypted, the decrypted files once packed."""
        config = self.settings.wiiu
        name = PurePosixPath(step.member or step.source.name).name
        common = decrypt.wiiu_common_key(self.settings)
        if common is None:
            raise moves.MoveError("no Wii U common key: add it under Console keys")
        work = moves.work_path(self.config, step.destination)
        try:
            work.mkdir()
        except FileExistsError as exc:
            raise moves.MoveError(f"{work} already exists (left by an interrupted run?)") from exc
        try:
            source = step.source
            if step.member is not None:
                source = work / UNPACKED / name
                source.parent.mkdir()
                self.extract(self.settings, step.source, step.member, source)
                listed = ((step.member_crc32 or "").lower(), step.member_size)
                if crc_and_size(self.config.copy_chunk_bytes, source) != listed:
                    raise moves.MoveError(f"{step.member} did not extract as the archive lists it")
            title = work / TITLE
            title.mkdir()
            game = title / TITLE
            try:
                with source.open("rb") as handle:
                    reader = wiiu.WuxReader(handle, config)
                    digests = wiiu.disc_digests(reader, _stoppable)
                    key = self._disc_key(step, reader)
                    info = wiiu.decrypt_game(reader, key, common, game, _stoppable)
            except wiiu.WiiUError as exc:
                raise moves.MoveError(f"{name}: {exc}; nothing was changed") from exc
            game.rename(title / config.title_folder.format(**asdict(info)))
            # Everything below compares with the decrypted files: the unzipped .wux goes now.
            _drop_unpacked(work)
            tree = self._tree(title)
            size = sum(each for each, _ in tree[1].values())
            self._zarchive(title, temp, size, "pack")
            shutil.rmtree(title)
            back = work / BACK
            self._zarchive(temp, back, size, "extract")
            if self._tree(back) != tree:
                raise moves.MoveError(f"the .wua of {name} does not give back the same files")
            return digests
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _disc_key(self, step, reader: wiiu.WuxReader) -> bytes:
        """The disc's key: its file in the set's keys folder, else the key of the stored
        keys.txt that opens it. Never shown or logged."""
        root = step.source.parents[len(PurePosixPath(step.rel_path).parts) - 1]
        key = disc_keys.find_key(self.settings, step.platform, root, step.rel_path, step.member)
        if key is None:
            key = wiiu.opening_key(reader, decrypt.wiiu_keys(self.settings))
        if key is None:
            raise moves.MoveError(
                f"no disc key for {step.source.name}: add it to the keys folder, or a keys.txt"
                " holding it under Console keys"
            )
        return key

    def _tree(self, root: Path) -> tuple[set[str], dict[str, tuple[int, str]]]:
        """The folders under `root`, and each file's size and SHA-1, by path."""
        folders, files = set(), {}
        for path in sorted(root.rglob("*")):
            stopping.check()
            name = path.relative_to(root).as_posix()
            if path.is_symlink():
                raise moves.MoveError(f"{name} is a link")
            if path.is_dir():
                folders.add(name)
                continue
            digest = hashlib.sha1(usedforsecurity=False)
            with path.open("rb") as handle:
                while chunk := handle.read(self.config.copy_chunk_bytes):
                    stopping.check()
                    digest.update(chunk)
            files[name] = (path.stat().st_size, digest.hexdigest())
        return folders, files

    def _zarchive(self, source: Path, output: Path, size: int, what: str) -> None:
        """`zarchive <source> <output>`: packs a folder into a new file (it refuses an existing
        one), or extracts a file into a folder. Its time limit grows with `size`."""
        config = self.settings.zarchive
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
            raise moves.MoveError(f"ZArchive could not {what} {source.name}: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stdout or "").strip().splitlines()
            told = detail[-1] if detail else f"it exited with {result.returncode}"
            raise moves.MoveError(f"ZArchive could not {what} {source.name}: {told}")

    def _trailing_fill(self, step) -> tuple[int, int] | None:
        """`cards.trailing_fill` of the original, read again (an unpacked copy is gone): a
        file or a zip member. None for a 7z member, which 7-Zip streams only for a while."""
        if step.member is not None and step.source.suffix.lower() != conversion.ZIP_SUFFIX:
            return None
        try:
            with cards.open_payload(step.source, step.member) as stream:
                return cards.trailing_fill(stream, self.config.copy_chunk_bytes, stopping.check)
        except (OSError, zipfile.BadZipFile, KeyError) as exc:
            raise moves.MoveError(f"cannot read {step.source.name} again: {exc}") from exc

    def _disc(self, step, temp: Path) -> str:
        """chdman makes the CHD; it must pass `verify`, and its tracks extracted back must
        equal the originals: the same data in order, and per file when there are several.
        For GameCube and Wii, dolphin-tool makes an RVZ instead (`_rvz`).

        A cue track file that ends in part of a sector is padded with zeros to a whole one
        first (maintainer, 2026-10-25: pad, "but add a warning that you did need to pad"):
        the tracks must then come back as the originals followed by those zeros. Returns the
        warning naming the padded files, or ""."""
        chdman = self.settings.chdman
        work = moves.work_path(self.config, step.destination)
        try:
            work.mkdir()
        except FileExistsError as exc:
            raise moves.MoveError(f"{work} already exists (left by an interrupted run?)") from exc
        try:
            disc = (
                self._unpack(step, work)
                if step.recipe == conversion.RECIPE_ARCHIVE_DISC
                else step.source
            )
            if disc.suffix.lower().lstrip(".") == cso.CSO:
                disc = self._decode_cso(disc, work)
            sheet = disc.suffix.lower().lstrip(".") in discs.SHEETS
            originals = discs.sheet_paths(disc) if sheet else [disc]
            pads = (
                discs.short_tracks(chdman, disc)
                if step.disc_mode == discs.CREATECD and disc.suffix.lower().lstrip(".") == discs.CUE
                else {}
            )
            each, whole = self._digests(originals, pads)
            if step.disc_mode == discs.RVZ:
                self._rvz(step, disc, whole, temp, work)
                return ""
            if pads:
                disc = self._pad(disc, pads, work)
            discs.create(chdman, step.disc_mode, disc, temp)
            # The checks below compare with the digests above: the unpacked copy goes now.
            _drop_unpacked(work)
            discs.verify(chdman, temp)
            back = work / "back"
            back.mkdir()
            if step.disc_mode == discs.CREATEDVD:
                image = back / "disc.iso"
                discs.extract_dvd(chdman, temp, image)
                tracks = [image]
            else:
                tracks = discs.extract_cd(chdman, temp, back)
            again, whole_again = self._digests(tracks)
            if whole_again != whole or (len(originals) > 1 and again != each):
                raise moves.MoveError(
                    f"the CHD of {step.source.name} does not give back the same tracks"
                )
            return _padded_warning(pads)
        except (discs.DiscError, cso.CsoError) as exc:
            temp.unlink(missing_ok=True)
            raise moves.MoveError(str(exc)) from exc
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _pad(self, cue: Path, pads: dict[Path, int], work: Path) -> Path:
        """The cue sheet to make the CHD from, its short tracks padded with zeros. Unpacked
        tracks are padded where they are; a disc in the folder is never changed, so its sheet
        and short tracks are copied to `work/source` and its other tracks linked there."""
        unpacked = work / UNPACKED
        if not cue.is_relative_to(unpacked):
            copy = unpacked / cue.name
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cue, copy)
            for track in discs.sheet_paths(cue):
                target = unpacked / track.relative_to(cue.parent)
                target.parent.mkdir(parents=True, exist_ok=True)
                if track in pads:
                    shutil.copyfile(track, target)
                else:
                    target.symlink_to(track.absolute())
            pads = {unpacked / t.relative_to(cue.parent): n for t, n in pads.items()}
            cue = copy
        for track, zeros in pads.items():
            with track.open("ab") as handle:
                handle.write(bytes(zeros))
        return cue

    def _decode_cso(self, source: Path, work: Path) -> Path:
        """The ISO a CSO holds, decoded into `work/source`; the CHD is made from it and
        checked against it."""
        if self.settings.cso is None:
            raise moves.MoveError("no cso settings: CSO images cannot be read")
        image = work / UNPACKED / f"{source.stem}.{discs.ISO}"
        image.parent.mkdir(parents=True, exist_ok=True)
        cso.decode(self.settings.cso, source, image)
        return image

    def _rvz(self, step, image: Path, sha1: str, temp: Path, work: Path) -> None:
        """dolphin-tool makes the RVZ; the disc it holds must have the image's SHA1."""
        dolphin = self.settings.dolphin
        user_dir = self.settings.paths.data_dir / dolphin.user_dir
        # dolphin-tool would replace an existing file: claim the temporary name first.
        temp.open("xb").close()
        discs.make_rvz(dolphin, user_dir, image, temp)
        _drop_unpacked(work)
        if discs.rvz_sha1(dolphin, user_dir, temp) != sha1:
            raise moves.MoveError(f"the RVZ of {step.source.name} does not hold the same disc")

    def _unpack(self, step, work: Path) -> Path:
        """Extract an archive's disc files to `work/source`, each checked against the CRC32
        and size the scan listed; return the cue sheet or ISO among them."""
        source = work / UNPACKED
        found = None
        for name, size, crc in step.inner:
            relative = PurePosixPath(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise moves.MoveError(f"{step.source.name} holds {name}, outside the archive")
            path = source.joinpath(*relative.parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            self.extract(self.settings, step.source, name, path)
            if not crc:
                raise moves.MoveError(f"the scan listed no CRC32 for {name}")
            if crc_and_size(self.config.copy_chunk_bytes, path) != (crc.lower(), size):
                raise moves.MoveError(f"{name} did not extract as the archive lists it")
            if relative.suffix.lower().lstrip(".") in (*discs.SHEETS, *discs.IMAGES):
                found = path
        if found is None:
            raise moves.MoveError(f"{step.source.name} holds no cue sheet or disc image")
        return found

    def _digests(
        self, paths: list[Path], pads: dict[Path, int] | None = None
    ) -> tuple[list[str], str]:
        """SHA1 of each file, and of all of them in order (the disc's data); a file in `pads`
        counts with that many zero bytes after it."""
        whole = hashlib.sha1(usedforsecurity=False)
        each = []
        for path in paths:
            one = hashlib.sha1(usedforsecurity=False)
            with path.open("rb") as handle:
                while chunk := handle.read(self.config.copy_chunk_bytes):
                    stopping.check()
                    one.update(chunk)
                    whole.update(chunk)
            zeros = bytes((pads or {}).get(path, 0))
            one.update(zeros)
            whole.update(zeros)
            each.append(one.hexdigest())
        return each, whole.hexdigest()

    def _unwrap(self, step, temp: Path) -> None:
        if not step.member_crc32:
            raise moves.MoveError(f"the scan listed no CRC32 for {step.member}")
        self.extract(self.settings, step.source, step.member, temp)
        crc, size = crc_and_size(self.config.copy_chunk_bytes, temp)
        if (crc, size) != (step.member_crc32.lower(), step.member_size):
            raise moves.MoveError(
                f"{step.member} extracted with CRC32 {crc} and {size} bytes; "
                f"the archive lists {step.member_crc32} and {step.member_size}"
            )
