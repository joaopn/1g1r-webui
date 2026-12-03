"""Wii U keys: each disc's own key, kept in the set's keys folder, and the key lists the user
adds (the common key, Cemu's keys.txt).

A disc's key sits in the set's `disc_keys_dir` (platforms.profiles.<id>) as "<disc>.key"
(the raw key bytes) or as "<disc>.zip" holding that one .key file, the way Redump's downloads
come. The folder is not part of the set's listing (scanner.inventory leaves it out).
"""

import hashlib
import string
import zipfile
from pathlib import Path, PurePosixPath

from g1r.config import Settings, WiiuKeysConfig

ZIP_SUFFIX = ".zip"


class KeyTextError(ValueError):
    """Uploaded key text that is not what it claims to be; the message is shown to the user."""


def _key_suffix(config: WiiuKeysConfig) -> str:
    return f".{config.key_extension}".lower()


def _hex_key(token: str, config: WiiuKeysConfig) -> bytes | None:
    """The key a hex string spells out, or None when it is not one key's worth of hex."""
    if not token or any(c not in string.hexdigits for c in token):
        return None
    try:
        key = bytes.fromhex(token)
    except ValueError:
        return None
    return key if len(key) == config.key_bytes else None


def parse_keys_txt(text: str, config: WiiuKeysConfig) -> list[bytes]:
    """The keys of a Cemu keys.txt: one key in hex per line, anything after the comment mark
    ignored, blank lines skipped. A line that is neither is refused with its number."""
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        token = line.split(config.comment, 1)[0].strip()
        if not token:
            continue
        key = _hex_key(token, config)
        if key is None:
            raise KeyTextError(f"line {number} is not a key ({config.key_bytes} bytes in hex)")
        found.append(key)
    return found


def read_common_key(data: bytes, config: WiiuKeysConfig) -> bytes:
    """The common key from an uploaded file: the raw bytes, or the key in hex (whitespace
    allowed). Refused unless its SHA-256 is the expected one."""
    key = data if len(data) == config.key_bytes else None
    if key is None:
        try:
            text = data.decode("ascii")
        except UnicodeDecodeError:
            text = ""
        key = _hex_key("".join(text.split()), config)
    if key is None:
        raise KeyTextError(
            f"the common key is {config.key_bytes} bytes, or that in hex; this file is neither"
        )
    if hashlib.sha256(key).hexdigest() != config.common_key_sha256.lower():
        raise KeyTextError("this is not the Wii U common key (its checksum differs)")
    return key


def _zipped_key(path: Path, config: WiiuKeysConfig) -> bytes | None:
    """The key a zip holds: exactly one .key member of the key's size, else None."""
    try:
        with zipfile.ZipFile(path) as archive:
            suffix = _key_suffix(config)
            members = [
                m
                for m in archive.infolist()
                if not m.is_dir() and PurePosixPath(m.filename).suffix.lower() == suffix
            ]
            if len(members) != 1 or members[0].file_size != config.key_bytes:
                return None
            key = archive.read(members[0])
    except (OSError, zipfile.BadZipFile, ValueError):
        return None
    return key if len(key) == config.key_bytes else None


def _key_file(path: Path, config: WiiuKeysConfig) -> bytes | None:
    """The key in a file of the keys folder (a .key file or a zip holding one), or None."""
    try:
        if not path.is_file():
            return None
        suffix = path.suffix.lower()
        if suffix == _key_suffix(config):
            if path.stat().st_size != config.key_bytes:
                return None
            return path.read_bytes()
        if suffix == ZIP_SUFFIX:
            return _zipped_key(path, config)
    except OSError:
        return None
    return None


def keys_folder(settings: Settings, platform: str, root: Path) -> Path | None:
    """The set's keys folder, or None when its platform keeps no disc keys."""
    name = settings.platforms.profiles[platform].disc_keys_dir
    return None if name is None else root / name


def find_key(
    settings: Settings, platform: str, root: Path, rel_path: str, member: str | None = None
) -> bytes | None:
    """The key of a disc: `rel_path` is the file in the set (a zip, or the bare image),
    `member` the image inside a zip. Looked up by the file's stem, then the member's."""
    folder = keys_folder(settings, platform, root)
    if folder is None:
        return None
    config = settings.wiiu_keys
    stems = [PurePosixPath(rel_path).stem]
    if member is not None:
        stems.append(PurePosixPath(member).stem)
    for stem in dict.fromkeys(stems):
        for suffix in (_key_suffix(config), ZIP_SUFFIX):
            key = _key_file(folder / f"{stem}{suffix}", config)
            if key is not None:
                return key
    return None


def set_keys(settings: Settings, platform: str, root: Path) -> list[tuple[str, bytes]]:
    """Every disc key in the set's keys folder as (disc name, key), sorted by name; files
    that hold no key of the right size are skipped."""
    folder = keys_folder(settings, platform, root)
    if folder is None or not folder.is_dir():
        return []
    found: dict[str, bytes] = {}
    for path in sorted(folder.iterdir()):
        key = _key_file(path, settings.wiiu_keys)
        if key is not None:
            found.setdefault(path.stem, key)
    return sorted(found.items())


def export_text(settings: Settings, keys: list[tuple[str, bytes]]) -> str:
    """The disc keys as Cemu's keys.txt: a first comment line, then one line per disc."""
    config = settings.wiiu_keys
    lines = [config.export_header]
    lines += [config.export_line.format(key=key.hex(), name=name) for name, key in keys]
    return "\n".join(lines) + "\n"
