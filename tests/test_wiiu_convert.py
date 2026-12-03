"""Wii U discs converted to Cemu's .wua in the app, each conversion adding a row to the Wii U
list, and a .wua identified through that list (igir cannot read either format): by its own
checksum, else by the folder checksum of the game it holds. Discs are built by the test with
random keys; ZArchive is the real tool where installed (the image), else a stand-in that packs
into a zip and unpacks it."""

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import zipfile
import zlib
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from g1r import (
    conversion,
    converter,
    db,
    decrypt,
    hasheous,
    hashing,
    moves,
    scanner,
    unmatched,
    wiiu,
)
from g1r.config import Settings, load_settings
from g1r.dat_registry import DatRegistry
from g1r.library import FolderEntry, LibraryStore
from g1r.web.app import create_app
from tests.test_lookups import FakeHasheous
from tests.waits import finished
from tests.wiiu_disc import WiiUDisc, build, to_wux

HAS_ZARCHIVE = shutil.which("zarchive") is not None
SYSTEM = "Nintendo - Wii U"
KEY_BYTES = 16
SHA1_BYTES = 20
# The disc layout (no paths in it): the shipped defaults.
CONFIG = load_settings({}).wiiu
# Packs a folder into a new zip (refusing an existing file, as ZArchive does), or unpacks one.
FAKE_ZARCHIVE = """#!{python}
import sys, zipfile
from pathlib import Path

source, output = Path(sys.argv[1]), Path(sys.argv[2])
if source.is_dir():
    if output.exists():
        print("The output file already exists")
        sys.exit(1)
    with zipfile.ZipFile(output, "x") as archive:
        for path in sorted(source.rglob("*")):
            name = path.relative_to(source).as_posix()
            if path.is_dir():
                archive.writestr(name + "/", b"")
            else:
                archive.write(path, name)
else:
    output.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(source) as archive:
        archive.extractall(output)
"""


@dataclass
class WiiUSet:
    client: TestClient
    folder: Path
    settings: Settings
    # Every call of the igir runner (a Wii U scan must make none).
    igir: list


@pytest.fixture
def zarchive(tmp_path) -> str:
    if HAS_ZARCHIVE:
        return "zarchive"
    program = tmp_path / "fake-zarchive"
    program.write_text(FAKE_ZARCHIVE.format(python=sys.executable))
    program.chmod(0o755)
    return str(program)


@pytest.fixture
def settings(make_settings, zarchive, keys_root):
    return make_settings({"zarchive": {"binary": zarchive}})


@pytest.fixture
def wiiu_set(settings, roms_root):
    folder = roms_root / "wiiu"
    folder.mkdir()
    (roms_root / "discarded").mkdir()
    calls: list = []

    def report_runner(*args, **kwargs):
        calls.append(args)
        return []

    with TestClient(create_app(settings, report_runner=report_runner)) as client:
        body = {"platform": "wiiu", "mount": "roms", "path": "wiiu", "label": "wiiu"}
        assert client.post("/api/folders", json=body).status_code == HTTPStatus.CREATED
        yield WiiUSet(client, folder, settings, calls)


@pytest.fixture
def disc(settings) -> WiiUDisc:
    return build(settings.wiiu)


def store_common_key(settings: Settings, key: bytes) -> None:
    """As the Console keys box keeps it (the upload checks a checksum a random key fails)."""
    (decrypt.keys_dir(settings) / settings.wiiu_keys.common_key_file).write_bytes(key)


def store_keys_txt(settings: Settings, *keys: bytes) -> None:
    lines = "".join(f"{k.hex()}  # a disc\n" for k in keys)
    (decrypt.keys_dir(settings) / settings.wiiu_keys.keys_txt_file).write_text(f"# keys\n{lines}")


def put_disc(folder: Path, name: str, disc: WiiUDisc, *, zipped=True, key=True, image=None):
    """`name`.zip holding `name`.wux (or a bare `name`.wux), its key in keys/ when `key`."""
    wux = to_wux(image or disc.image, CONFIG)
    if zipped:
        with zipfile.ZipFile(folder / f"{name}.zip", "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(f"{name}.wux", wux)
    else:
        (folder / f"{name}.wux").write_bytes(wux)
    if key:
        (folder / "keys").mkdir(exist_ok=True)
        (folder / "keys" / f"{name}.key").write_bytes(disc.disc_key)


def checked(client) -> dict:
    """Check files, then the conversion rows by path."""
    assert client.post("/api/folders/wiiu/check").status_code == HTTPStatus.ACCEPTED
    finished(client, "wiiu")
    return conversion_rows(client)


def conversion_rows(client) -> dict:
    return {r["rel_path"]: r for r in client.get("/api/folders/wiiu/conversion").json()["rows"]}


def convert(client) -> dict:
    plan = client.post("/api/folders/wiiu/convert/preview", json={}).json()
    assert plan["problems"] == [], plan["problems"]
    started = client.post("/api/folders/wiiu/convert", json={"token": plan["token"]})
    assert started.status_code == HTTPStatus.ACCEPTED, started.json()
    return finished(client, "wiiu", "run")


def scan(client) -> dict:
    assert client.post("/api/folders/wiiu/scan").status_code == HTTPStatus.ACCEPTED
    return finished(client, "wiiu")


def connect(settings: Settings) -> sqlite3.Connection:
    return db.open_database(settings)


def wiiu_list(settings: Settings) -> list[tuple]:
    """The Wii U list's rows: folder checksum, disc size, CRC32, MD5, SHA-1, .wua size, SHA-1."""
    with connect(settings) as conn:
        return [
            tuple(r)
            for r in conn.execute(
                "SELECT folder_sha1, disc_size, disc_crc32, disc_md5, disc_sha1, wua_size, "
                "wua_sha1 FROM wiiu_list ORDER BY folder_sha1"
            )
        ]


def folder_checksum(files: dict[str, bytes]) -> str:
    """The folder checksum worked out by hand: each file in sorted path order, as its path, a
    NUL, its size in decimal, a NUL, its bytes; one SHA-1 over all of it."""
    digest = hashlib.sha1()
    for path in sorted(files):
        digest.update(f"{path}\0{len(files[path])}\0".encode() + files[path])
    return digest.hexdigest()


def list_row(disc: WiiUDisc, wua: Path) -> tuple:
    """The row a conversion of `disc` into `wua` adds to the Wii U list."""
    data = wua.read_bytes()
    return (
        folder_checksum(disc.files),
        *digests_of(disc.image),
        len(data),
        hashlib.sha1(data).hexdigest(),
    )


def digests_of(image: bytes) -> tuple:
    return (
        len(image),
        f"{zlib.crc32(image):08x}",
        hashlib.md5(image).hexdigest(),
        hashlib.sha1(image).hexdigest(),
    )


def dat_of(games: dict[str, bytes]) -> bytes:
    """A Redump-style DAT: one disc image per game, by name."""
    entries = "".join(
        f'<game name="{name}"><description>{name}</description>'
        f'<rom name="{name}.wud" size="{len(image)}" crc="{zlib.crc32(image):08x}" '
        f'md5="{hashlib.md5(image).hexdigest()}" sha1="{hashlib.sha1(image).hexdigest()}"/>'
        "</game>"
        for name, image in games.items()
    )
    return (
        f'<?xml version="1.0"?><datafile><header><name>{SYSTEM}</name>'
        f"<description>{SYSTEM}</description><version>1</version></header>"
        f"{entries}</datafile>"
    ).encode()


def unpacked(settings: Settings, wua: Path, into: Path) -> dict[str, bytes]:
    """The files a .wua holds, extracted with the configured ZArchive, by path."""
    subprocess.run([settings.zarchive.binary, str(wua), str(into)], check=True, capture_output=True)
    return {p.relative_to(into).as_posix(): p.read_bytes() for p in into.rglob("*") if p.is_file()}


# Proposals ---------------------------------------------------------------------------


def test_a_zipped_or_bare_disc_with_its_key_file_is_proposed(wiiu_set, disc):
    client, folder, settings = wiiu_set.client, wiiu_set.folder, wiiu_set.settings
    store_common_key(settings, disc.common_key)
    put_disc(folder, "Game (USA)", disc)
    put_disc(folder, "Bare (Europe)", disc, zipped=False)
    rows = checked(client)
    zipped, bare = rows["Game (USA).zip"], rows["Bare (Europe).wux"]
    assert (zipped["status"], zipped["output"]) == (conversion.MAKE_WUA, "Game (USA).wua")
    assert (bare["status"], bare["output"]) == (conversion.MAKE_WUA, "Bare (Europe).wua")
    assert zipped["note"].startswith("unzipped to a work folder, decrypted with the disc key")
    assert bare["note"] == "decrypted with the disc key and the common key, packed as Cemu's .wua"
    assert zipped["originals_to"].endswith("discarded/wiiu/originals/Game (USA).zip")
    # The free space reserved: the unzipped .wux, the game, the .wua and the game read back.
    wux_size = bare["size"]
    assert zipped["output_bytes"] == wux_size * len(("wux", "game", "wua", "back"))
    assert bare["output_bytes"] == wux_size * len(("game", "wua", "back"))
    # The keys never leave the server.
    page = client.get("/api/folders/wiiu/conversion").text.lower()
    assert disc.disc_key.hex() not in page and disc.common_key.hex() not in page


def test_without_the_common_key_a_disc_is_flagged_and_can_be_set_aside(wiiu_set, disc):
    client, folder = wiiu_set.client, wiiu_set.folder
    put_disc(folder, "Game (USA)", disc)
    row = checked(client)["Game (USA).zip"]
    assert row["status"] == conversion.FLAGGED
    assert row["note"] == (
        "disc key found; to convert it, add the Wii U common key under Console keys on this page"
    )
    listed = client.get("/api/folders/wiiu/conversion").json()
    assert listed["cannot_convert"] == ["Game (USA).zip"]


def test_without_a_keys_folder_a_disc_is_flagged(wiiu_set, disc):
    client, folder, settings = wiiu_set.client, wiiu_set.folder, wiiu_set.settings
    store_common_key(settings, disc.common_key)
    put_disc(folder, "Game (USA)", disc, key=False)
    row = checked(client)["Game (USA).zip"]
    assert row["status"] == conversion.FLAGGED
    assert row["note"] == (
        "no keys subfolder: create keys/ in this set and put each disc's zipped key from the "
        "keys set there, named like the disc: keys/Game (USA).zip"
    )
    # Another disc's key in keys.txt does not open it.
    store_keys_txt(settings, os.urandom(KEY_BYTES))
    assert conversion_rows(client)["Game (USA).zip"]["status"] == conversion.FLAGGED


def test_without_its_key_in_the_keys_folder_a_disc_is_flagged(wiiu_set, disc):
    client, folder, settings = wiiu_set.client, wiiu_set.folder, wiiu_set.settings
    store_common_key(settings, disc.common_key)
    put_disc(folder, "Game (USA)", disc, key=False)
    put_disc(folder, "Other (USA)", build(settings.wiiu))
    row = checked(client)["Game (USA).zip"]
    assert row["status"] == conversion.FLAGGED
    assert row["note"] == (
        "no disc key: put this disc's zipped key from the keys set in keys/ as "
        "keys/Game (USA).zip (or keys/Game (USA).key), or add a keys.txt holding it under "
        "Console keys"
    )


def test_without_the_disc_key_and_the_common_key_a_disc_says_both(wiiu_set, disc):
    client, folder = wiiu_set.client, wiiu_set.folder
    put_disc(folder, "Game (USA)", disc, key=False)
    (folder / "keys").mkdir()
    row = checked(client)["Game (USA).zip"]
    assert row["status"] == conversion.FLAGGED
    assert row["note"] == (
        "no disc key: put this disc's zipped key from the keys set in keys/ as "
        "keys/Game (USA).zip (or keys/Game (USA).key), or add a keys.txt holding it under "
        "Console keys; also add the Wii U common key under Console keys on this page"
    )


def test_a_key_only_in_keys_txt_is_found_by_trying_it_once(wiiu_set, disc, monkeypatch):
    client, folder, settings = wiiu_set.client, wiiu_set.folder, wiiu_set.settings
    store_common_key(settings, disc.common_key)
    put_disc(folder, "Game (USA)", disc, key=False)
    store_keys_txt(settings, os.urandom(KEY_BYTES), disc.disc_key)
    tried = []

    def opening_key(reader, keys):
        tried.append(len(keys))
        return original(reader, keys)

    original = wiiu.opening_key
    monkeypatch.setattr(wiiu, "opening_key", opening_key)
    assert checked(client)["Game (USA).zip"]["status"] == conversion.MAKE_WUA
    count = len(tried)
    assert count
    # Asked again (every page asks): remembered, the disc is not opened again.
    assert conversion_rows(client)["Game (USA).zip"]["status"] == conversion.MAKE_WUA
    assert len(tried) == count
    # A new keys.txt is tried again: without the disc's key, the disc is flagged.
    store_keys_txt(settings, os.urandom(KEY_BYTES))
    assert conversion_rows(client)["Game (USA).zip"]["status"] == conversion.FLAGGED
    assert len(tried) > count


# Converting ----------------------------------------------------------------------------


def test_a_zipped_disc_becomes_a_wua_and_the_zip_comes_back_on_restore(wiiu_set, disc, tmp_path):
    client, folder, settings = wiiu_set.client, wiiu_set.folder, wiiu_set.settings
    store_common_key(settings, disc.common_key)
    put_disc(folder, "Game (USA)", disc)
    original = (folder / "Game (USA).zip").read_bytes()
    checked(client)
    run = convert(client)
    assert (run["status"], run["message"]) == ("done", "1 file converted"), run["failed"]
    wua = folder / "Game (USA).wua"
    # The folder holds the .wua and the keys only: no work folder, no temporary file.
    assert sorted(p.name for p in folder.iterdir()) == ["Game (USA).wua", "keys"]
    originals = settings.paths.roms_root / "discarded" / "wiiu" / "originals"
    assert (originals / "Game (USA).zip").read_bytes() == original
    # Cemu's layout: one "<title ID>_v<version>" folder holding the game's files.
    title = f"{disc.title_id}_v{disc.version}"
    files = unpacked(settings, wua, tmp_path / "out")
    assert files == {f"{title}/{path}": data for path, data in disc.files.items()}
    # One row in the Wii U list: the disc, the folder checksum of the decrypted title folder,
    # the .wua.
    read = wiiu.read_tree(tmp_path / "out" / title, settings.hashing.chunk_bytes, lambda: None)
    assert read.checksum == folder_checksum(disc.files)
    row = list_row(disc, wua)
    assert wiiu_list(settings) == [row]
    # The .wua's own SHA-1 is in the scan's file cache already: a scan does not read it.
    with connect(settings) as conn:
        cached = conn.execute(
            "SELECT size, mtime_ns, value FROM file_cache WHERE rel_path = ? AND step = ?",
            ("Game (USA).wua", wiiu.WUA_SHA1_STEP),
        ).fetchone()
    assert tuple(cached) == (wua.stat().st_size, wua.stat().st_mtime_ns, f'"{row[-1]}"')
    rows = conversion_rows(client)
    assert rows["Game (USA).wua"]["status"] == conversion.DONE and "Game (USA).zip" not in rows

    gone = client.get("/api/folders/wiiu/discarded").json()["reasons"][0]["files"][0]
    back = client.post("/api/folders/wiiu/restore", json={"operation_ids": [gone["operation_id"]]})
    assert back.status_code == HTTPStatus.ACCEPTED, back.json()
    assert finished(client, "wiiu", "run")["message"] == "1 file restored"
    assert (folder / "Game (USA).zip").read_bytes() == original and not wua.exists()
    # The list belongs to the app: restoring the original leaves it alone.
    assert wiiu_list(settings) == [row]
    # Converted again: its row is replaced, not added again.
    checked(client)
    assert convert(client)["message"] == "1 file converted"
    assert wiiu_list(settings) == [list_row(disc, wua)]


def test_a_damaged_disc_fails_and_leaves_its_original(wiiu_set, disc):
    client, folder, settings = wiiu_set.client, wiiu_set.folder, wiiu_set.settings
    store_common_key(settings, disc.common_key)
    broken = bytearray(disc.image)
    broken[disc.hashed_at] ^= 1
    put_disc(folder, "Game (USA)", disc, image=bytes(broken))
    original = (folder / "Game (USA).zip").read_bytes()
    checked(client)
    run = convert(client)
    assert run["status"] == "failed"
    [failed] = run["failed"]
    assert failed["rel_path"] == "Game (USA).zip"
    assert f"{disc.hashed_file} does not match its hash: {wiiu.BAD_DUMP}" in failed["error"]
    assert failed["error"].endswith("nothing was changed")
    assert sorted(p.name for p in folder.iterdir()) == ["Game (USA).zip", "keys"]
    assert (folder / "Game (USA).zip").read_bytes() == original
    assert not (settings.paths.roms_root / "discarded" / "wiiu").exists()
    assert wiiu_list(settings) == []
    # It is offered for discarded/ with what cannot be converted.
    listed = client.get("/api/folders/wiiu/conversion").json()
    assert listed["cannot_convert"] == ["Game (USA).zip"]


@pytest.mark.skipif(not HAS_ZARCHIVE, reason="ZArchive is in the image, its build runs this")
def test_the_real_zarchive_packs_the_same_folder_into_the_same_file(make_settings, tmp_path):
    settings = make_settings()
    tool = converter.Converter(settings)
    # Neither sorted nor reverse-sorted, so no listing order happens to match either way.
    files = {
        "title/meta/zeta.xml": b"<zeta/>",
        "title/code/app.rpx": b"rpx",
        "title/content/b.bin": b"b" * 3,
        "title/meta/alpha.xml": b"<alpha/>",
        "title/content/a.bin": b"a" * 5,
        "title/code/Zfirst.rpl": b"rpl",
        "title/content/sub/c.bin": b"",
        "title/meta/middle.xml": b"<middle/>",
    }
    trees = []
    for name, order in (("one", list(files)), ("two", list(reversed(files)))):
        for path in order:
            (tmp_path / name / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name / path).write_bytes(files[path])
        (tmp_path / name / "title" / "empty").mkdir()
        trees.append(tmp_path / name)
    for tree, packed in zip(trees, ("a.wua", "b.wua"), strict=True):
        tool._zarchive(tree, tmp_path / packed, 1, "pack")
    assert (tmp_path / "a.wua").read_bytes() == (tmp_path / "b.wua").read_bytes()
    # The packer adds the files in sorted path order, whatever order the folder lists them in.
    shown = subprocess.run(
        [settings.zarchive.binary, str(trees[0]), str(tmp_path / "c.wua")],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    added = [line.removeprefix("Adding ") for line in shown if line.startswith("Adding ")]
    assert added == sorted(files)
    with pytest.raises(moves.MoveError, match="already exists"):
        tool._zarchive(trees[0], tmp_path / "a.wua", 1, "pack")
    tool._zarchive(tmp_path / "a.wua", tmp_path / "back", 1, "extract")
    assert tool._tree(tmp_path / "back") == tool._tree(trees[0])


# Identifying a .wua through the Wii U list ----------------------------------------------


@pytest.fixture
def recorded_set(settings, roms_root):
    """A Wii U set of .wua files (junk bytes: no game inside), two in the Wii U list by their
    own checksum, one of those listed in the DAT; Hasheous on."""
    folder = roms_root / "wiiu"
    folder.mkdir()
    for name in ("Known.wua", "Unknown.wua", "Outside.wua"):
        (folder / name).write_bytes(os.urandom(KEY_BYTES))
    store = LibraryStore(settings)
    store.update(
        lambda lib: lib.folders.append(
            FolderEntry(label="wiiu", platform="wiiu", mount="roms", path="wiiu")
        )
    )
    store.update(lambda lib: setattr(lib.lookups, "hasheous", True))
    conn = db.open_database(settings)
    registry = DatRegistry(settings, store, lambda url: b"")
    known, other = os.urandom(len(SYSTEM)), os.urandom(len(SYSTEM) + 1)
    registry.add_upload(conn, "wiiu", dat_of({"Game (USA)": known}), "wiiu.dat")
    for rel, image in (("Known.wua", known), ("Unknown.wua", other)):
        data = (folder / rel).read_bytes()
        conn.execute(
            "INSERT INTO wiiu_list VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                os.urandom(SHA1_BYTES).hex(),
                *digests_of(image),
                len(data),
                hashlib.sha1(data).hexdigest(),
            ),
        )
    return store, registry, conn, digests_of(other)


def test_a_scan_identifies_a_wua_by_its_listed_disc_without_igir(settings, recorded_set):
    store, registry, conn, other = recorded_set

    def igir(*args, **kwargs):
        raise AssertionError("igir must not run on a Wii U set")

    post = FakeHasheous()
    folder_scanner = scanner.Scanner(settings, store, registry, igir, lookup_post=post)
    folder_scanner.run(conn, folder_scanner.start(conn, "wiiu"), "wiiu")
    scan_row = conn.execute("SELECT status, message FROM scan").fetchone()
    assert scan_row["status"] == "done", scan_row["message"]
    identity = conn.execute("SELECT rel_path, game_name, method, dat_sha1 FROM identity").fetchall()
    dat_sha1 = conn.execute("SELECT sha1 FROM dat_version").fetchone()[0]
    assert [tuple(r) for r in identity] == [
        ("Known.wua", "Game (USA)", scanner.METHOD_CHECKSUM, dat_sha1)
    ]
    # Hasheous is asked with the listed disc, never the file's own checksum.
    size, crc32, md5, sha1 = other
    assert post.asked == [{"crc": crc32, "md5": md5, "sha1": sha1}]
    hashes = conn.execute(
        "SELECT size, crc32, md5, sha1 FROM content_hash WHERE rel_path = 'Unknown.wua'"
    ).fetchall()
    assert [tuple(h) for h in hashes] == [other]
    reasons = {r["rel_path"]: r["hasheous"] for r in unmatched.rows(conn, "wiiu", True)}
    assert reasons["Outside.wua"] == {
        "status": hasheous.SKIPPED,
        "detail": "not in the Wii U list (its disc was never converted here)",
    }
    assert reasons["Unknown.wua"]["status"] != hasheous.SKIPPED
    # Outside.wua could not be unpacked to read its folder checksum: nothing is left of it.
    folder = settings.paths.roms_root / "wiiu"
    assert sorted(p.name for p in folder.iterdir()) == ["Known.wua", "Outside.wua", "Unknown.wua"]


def test_a_wua_has_no_content_hash_of_its_own(settings, tmp_path):
    wua = tmp_path / "Game.wua"
    wua.write_bytes(os.urandom(KEY_BYTES))
    assert hashing.content_hashes(settings, "wiiu", wua) == []
    disc = hashing.ContentHash(hashing.FULL, *digests_of(b"disc"))
    assert hashing.content_hashes(settings, "wiiu", wua, recorded=disc) == [disc]


# The list stays with the app -----------------------------------------------------------


def identities(settings: Settings) -> dict[str, str]:
    with connect(settings) as conn:
        return dict(conn.execute("SELECT rel_path, game_name FROM identity").fetchall())


def converted_and_scanned(wiiu_set, disc: WiiUDisc) -> None:
    """`disc` converted to "Game (USA).wua", its DAT uploaded, the set scanned."""
    client, folder, settings = wiiu_set.client, wiiu_set.folder, wiiu_set.settings
    store_common_key(settings, disc.common_key)
    put_disc(folder, "Game (USA)", disc)
    checked(client)
    assert convert(client)["message"] == "1 file converted"
    dat = dat_of({"Game (USA)": disc.image})
    uploaded = client.post("/api/dats/wiiu/upload", files={"file": ("wiiu.dat", dat)})
    assert uploaded.status_code == HTTPStatus.OK, uploaded.json()
    assert scan(client)["status"] == "done"
    assert identities(settings) == {"Game (USA).wua": "Game (USA)"}


def test_a_wua_is_identified_again_after_its_set_is_removed_and_added_back(wiiu_set, disc):
    client, settings = wiiu_set.client, wiiu_set.settings
    converted_and_scanned(wiiu_set, disc)
    row = wiiu_list(settings)
    assert client.delete("/api/folders/wiiu").status_code == HTTPStatus.NO_CONTENT
    assert wiiu_list(settings) == row
    body = {"platform": "wiiu", "mount": "roms", "path": "wiiu", "label": "wiiu"}
    assert client.post("/api/folders", json=body).status_code == HTTPStatus.CREATED
    done = scan(client)
    assert (done["status"], done["message"]) == ("done", "1 of 1 ROM files identified")
    assert identities(settings) == {"Game (USA).wua": "Game (USA)"}
    assert wiiu_set.igir == []


def test_a_wua_made_elsewhere_is_identified_by_its_folder_checksum(
    wiiu_set, disc, tmp_path, monkeypatch
):
    client, folder, settings = wiiu_set.client, wiiu_set.folder, wiiu_set.settings
    converted_and_scanned(wiiu_set, disc)
    # Packed again with an update folder and a hidden folder beside the game, as another
    # tool may: other bytes, the same game folder.
    wua = folder / "Game (USA).wua"
    out = tmp_path / "elsewhere"
    unpacked(settings, wua, out)
    (out / "0005000e10abc000_v16" / "content").mkdir(parents=True)
    (out / "0005000e10abc000_v16" / "content" / "patch.bin").write_bytes(b"update")
    (out / ".hidden").mkdir()
    (out / ".hidden" / "note.txt").write_bytes(b"not a title")
    wua.unlink()
    subprocess.run([settings.zarchive.binary, str(out), str(wua)], check=True, capture_output=True)
    own = hashlib.sha1(wua.read_bytes()).hexdigest()
    assert own not in {r[-1] for r in wiiu_list(settings)}
    runs = []

    def counted(*args):
        runs.append(args)
        return original(*args)

    original = wiiu.run_zarchive
    monkeypatch.setattr(wiiu, "run_zarchive", counted)
    for _ in range(len(("unpacked", "cached"))):
        done = scan(client)
        assert (done["status"], done["message"]) == ("done", "1 of 1 ROM files identified")
        assert identities(settings) == {"Game (USA).wua": "Game (USA)"}
        # Unpacked once, into a work folder deleted right after; the next scan reads the cache.
        assert len(runs) == 1
        assert sorted(p.name for p in folder.iterdir()) == ["Game (USA).wua", "keys"]
    # A .wua the list knows nothing of stays unmatched.
    stranger = build(settings.wiiu)
    (tmp_path / "stranger" / "0005000010def000_v0").mkdir(parents=True)
    for path, data in stranger.files.items():
        (tmp_path / "stranger" / "0005000010def000_v0" / path).parent.mkdir(
            parents=True, exist_ok=True
        )
        (tmp_path / "stranger" / "0005000010def000_v0" / path).write_bytes(data)
    subprocess.run(
        [settings.zarchive.binary, str(tmp_path / "stranger"), str(folder / "Other.wua")],
        check=True,
        capture_output=True,
    )
    assert scan(client)["status"] == "done"
    assert identities(settings) == {"Game (USA).wua": "Game (USA)"}


def test_a_renamed_discarded_and_restored_wua_is_still_identified(wiiu_set, settings):
    client, folder = wiiu_set.client, wiiu_set.folder
    usa = build(settings.wiiu)
    # One common key opens every disc.
    europe = build(settings.wiiu, usa.common_key)
    store_common_key(settings, usa.common_key)
    put_disc(folder, "game-us", usa)
    put_disc(folder, "game-eu", europe)
    checked(client)
    assert convert(client)["message"] == "2 files converted"
    dat = dat_of({"Game (USA)": usa.image, "Game (Europe)": europe.image})
    uploaded = client.post("/api/dats/wiiu/upload", files={"file": ("wiiu.dat", dat)})
    assert uploaded.status_code == HTTPStatus.OK, uploaded.json()
    assert scan(client)["status"] == "done"
    assert identities(settings) == {"game-us.wua": "Game (USA)", "game-eu.wua": "Game (Europe)"}
    rows = wiiu_list(settings)
    assert len(rows) == len(("usa", "europe"))

    # Renamed to its DAT name (Europe waits: 1G1R proposes it for discarded/): the list is
    # left alone, and still identifies it.
    client.put("/api/settings/rename-mode", json={"mode": "recommended"})
    preview = client.post("/api/folders/wiiu/rename/preview", json={}).json()
    started = client.post("/api/folders/wiiu/rename", json={"token": preview["token"]})
    assert started.status_code == HTTPStatus.ACCEPTED, started.json()
    assert finished(client, "wiiu", "run")["message"] == "1 file renamed"
    assert wiiu_list(settings) == rows
    assert scan(client)["status"] == "done"
    assert identities(settings) == {
        "Game (USA).wua": "Game (USA)",
        "game-eu.wua": "Game (Europe)",
    }

    # 1G1R keeps the USA disc: Europe goes to discarded/ and comes back.
    preview = client.post("/api/folders/wiiu/apply/preview", json={}).json()
    assert [m["rel_path"] for m in preview["moves"]] == ["game-eu.wua"]
    client.post("/api/folders/wiiu/apply", json={"token": preview["token"]})
    assert finished(client, "wiiu", "run")["status"] == "done"
    assert not (folder / "game-eu.wua").exists()
    assert wiiu_list(settings) == rows
    reasons = {r["id"]: r for r in client.get("/api/folders/wiiu/discarded").json()["reasons"]}
    [gone] = reasons["1g1r"]["files"]
    assert gone["rel_path"] == "game-eu.wua"
    client.post("/api/folders/wiiu/restore", json={"operation_ids": [gone["operation_id"]]})
    assert finished(client, "wiiu", "run")["message"] == "1 file restored"
    assert (folder / "game-eu.wua").is_file()
    assert wiiu_list(settings) == rows
    assert scan(client)["status"] == "done"
    assert identities(settings) == {
        "Game (USA).wua": "Game (USA)",
        "game-eu.wua": "Game (Europe)",
    }
    assert wiiu_set.igir == []


def test_the_wiiu_list_downloads_as_csv_named_from_the_redump_dat(wiiu_set, settings):
    client = wiiu_set.client
    known, other = os.urandom(len(SYSTEM)), os.urandom(len(SYSTEM) + 1)
    # The list's rows (as the table holds them), each as a CSV line without its name.
    lines = {}
    with connect(settings) as conn:
        for image in (known, other):
            folder_sha1, wua_sha1 = os.urandom(SHA1_BYTES).hex(), os.urandom(SHA1_BYTES).hex()
            size, crc32, md5, sha1 = digests_of(image)
            conn.execute(
                "INSERT INTO wiiu_list VALUES (?, ?, ?, ?, ?, ?, ?)",
                (folder_sha1, size, crc32, md5, sha1, size + 1, wua_sha1),
            )
            lines[image] = f"{size},{crc32},{md5},{sha1},{folder_sha1},{size + 1},{wua_sha1}"
    header = "name,disc_size,disc_crc32,disc_md5,disc_sha1,folder_sha1,wua_size,wua_sha1"
    by_sha1 = sorted((known, other), key=lambda image: hashlib.sha1(image).hexdigest())

    got = client.get("/api/wiiu/list.csv")
    assert got.status_code == HTTPStatus.OK
    assert got.headers["content-disposition"] == 'attachment; filename="wiiu-list.csv"'
    assert got.headers["content-type"].startswith("text/csv")
    # Without a Redump DAT every name is empty: rows by the disc's SHA-1.
    assert got.text.splitlines() == [header, *(f",{lines[image]}" for image in by_sha1)]

    with connect(settings) as conn:
        registry = DatRegistry(settings, LibraryStore(settings), lambda url: b"")
        dat = dat_of({"Game (USA)": known})
        registry.add(conn, "wiiu", dat, source="redump", origin=None, original_name="wiiu.dat")
    # The disc in the DAT gets the game's name and comes first; the other stays unnamed.
    assert client.get("/api/wiiu/list.csv").text.splitlines() == [
        header,
        f"Game (USA),{lines[known]}",
        f",{lines[other]}",
    ]
    platforms = client.get("/api/meta").json()["platforms"]
    assert platforms["wiiu"]["wiiu_list"] is True
    assert not all(p["wiiu_list"] for p in platforms.values())
