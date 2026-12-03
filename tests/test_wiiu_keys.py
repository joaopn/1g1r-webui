"""Wii U keys: each disc's key in the set's keys folder, the common key and keys.txt added in
the web UI, and the keys.txt download. Every key here is random bytes made by the test."""

import hashlib
import os
import zipfile
from http import HTTPStatus
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from g1r import decrypt, disc_keys, scanner
from g1r.web.app import create_app
from tests.waits import finished

KEY_BYTES = 16
COMMON_KEY = os.urandom(KEY_BYTES)


def zip_of(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


@pytest.fixture
def settings(make_settings):
    # The common key's checksum is that of the test's random key, never the real one.
    return make_settings(
        {"wiiu_keys": {"common_key_sha256": hashlib.sha256(COMMON_KEY).hexdigest()}}
    )


@pytest.fixture
def wiiu(settings, roms_root):
    """A started app with a Wii U set and an NES set (labels = platforms)."""
    (roms_root / "discarded").mkdir()
    for platform in ("wiiu", "nes"):
        (roms_root / platform).mkdir()
    with TestClient(create_app(settings, report_runner=lambda *a, **_: [])) as client:
        for platform in ("wiiu", "nes"):
            body = {"platform": platform, "mount": "roms", "path": platform, "label": platform}
            assert client.post("/api/folders", json=body).status_code == HTTPStatus.CREATED
        yield client, roms_root / "wiiu"


# A disc's key in the keys folder ---------------------------------------------------


def test_a_disc_key_is_found_by_the_disc_name(settings, tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    bare, zipped = os.urandom(KEY_BYTES), os.urandom(KEY_BYTES)
    (keys / "Bare (USA).key").write_bytes(bare)
    zip_of(keys / "Zipped (Europe).zip", {"Zipped (Europe).key": zipped})
    assert disc_keys.find_key(settings, "wiiu", tmp_path, "Bare (USA).wux") == bare
    in_zip = disc_keys.find_key(settings, "wiiu", tmp_path, "Bare (USA).zip", "Bare (USA).wux")
    assert in_zip == bare
    assert disc_keys.find_key(settings, "wiiu", tmp_path, "sub/Zipped (Europe).zip") == zipped


def test_a_disc_key_is_found_by_the_name_inside_the_zip(settings, tmp_path):
    (tmp_path / "keys").mkdir()
    key = os.urandom(KEY_BYTES)
    (tmp_path / "keys" / "Game (Japan).key").write_bytes(key)
    assert disc_keys.find_key(settings, "wiiu", tmp_path, "renamed.zip", "Game (Japan).wux") == key
    assert disc_keys.find_key(settings, "wiiu", tmp_path, "renamed.zip") is None


def test_a_missing_or_malformed_key_is_none(settings, tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "Short.key").write_bytes(os.urandom(KEY_BYTES - 1))
    zip_of(keys / "Long.zip", {"Long.key": os.urandom(KEY_BYTES + 1)})
    zip_of(keys / "Two.zip", {"a.key": os.urandom(KEY_BYTES), "b.key": os.urandom(KEY_BYTES)})
    (keys / "Broken.zip").write_bytes(b"not a zip")
    for disc in ("Missing.wux", "Short.wux", "Long.zip", "Two.zip", "Broken.zip"):
        assert disc_keys.find_key(settings, "wiiu", tmp_path, disc) is None, disc
    # A platform without a keys folder has no disc keys.
    assert disc_keys.find_key(settings, "nes", tmp_path, "Short.wux") is None


# keys.txt and the common key ----------------------------------------------------------


def test_keys_txt_lines_are_keys_comments_or_blank(settings):
    first, second = os.urandom(KEY_BYTES), os.urandom(KEY_BYTES)
    text = f"# Cemu keys\n\n  {first.hex()}  # Game (USA)\n{second.hex().upper()}\n   # done\n"
    assert disc_keys.parse_keys_txt(text, settings.wiiu_keys) == [first, second]
    bad = f"{first.hex()}\n# fine\n{first.hex()[:-1]}  # one digit short\n"
    with pytest.raises(disc_keys.KeyTextError, match="line 3 is not a key"):
        disc_keys.parse_keys_txt(bad, settings.wiiu_keys)


def test_keys_txt_is_added_counted_and_removed(wiiu, settings, keys_root):
    client, _ = wiiu
    first, second = os.urandom(KEY_BYTES), os.urandom(KEY_BYTES)
    text = f"# mine\n{first.hex()} # one\n\n{second.hex()}\n".encode()
    added = client.post("/api/keys/wiiu_keys", files={"file": ("keys.txt", text)})
    assert added.json()["wiiu_keys"] == len([first, second])
    assert decrypt.wiiu_keys(settings) == [first, second]
    stored = keys_root / settings.wiiu_keys.keys_txt_file
    assert stored.stat().st_mode & 0o777 == settings.decryption.file_mode
    bad = client.post("/api/keys/wiiu_keys", files={"file": ("keys.txt", b"# ok\nnot a key\n")})
    assert bad.status_code == HTTPStatus.BAD_REQUEST and "line 2" in bad.json()["detail"]
    assert decrypt.wiiu_keys(settings) == [first, second]
    assert client.delete("/api/keys/wiiu_keys").json()["wiiu_keys"] is None
    assert decrypt.wiiu_keys(settings) == []


def test_the_common_key_is_added_as_bytes_or_hex_and_checked(wiiu, settings, keys_root):
    client, _ = wiiu
    stored = keys_root / settings.wiiu_keys.common_key_file
    binary = client.post("/api/keys/wiiu_common_key", files={"file": ("key.bin", COMMON_KEY)})
    assert binary.json()["wiiu_common_key"] is True and stored.read_bytes() == COMMON_KEY
    assert client.delete("/api/keys/wiiu_common_key").json()["wiiu_common_key"] is False
    hex_text = f"  {COMMON_KEY.hex()[:KEY_BYTES]}\n{COMMON_KEY.hex()[KEY_BYTES:]}\n".encode()
    text = client.post("/api/keys/wiiu_common_key", files={"file": ("key.txt", hex_text)})
    assert text.json()["wiiu_common_key"] is True and stored.read_bytes() == COMMON_KEY
    assert stored.stat().st_mode & 0o777 == settings.decryption.file_mode
    client.delete("/api/keys/wiiu_common_key")
    wrong = client.post(
        "/api/keys/wiiu_common_key", files={"file": ("key.bin", os.urandom(KEY_BYTES))}
    )
    assert wrong.status_code == HTTPStatus.BAD_REQUEST
    assert "not the Wii U common key" in wrong.json()["detail"]
    junk = client.post("/api/keys/wiiu_common_key", files={"file": ("key.txt", b"xyz")})
    assert junk.status_code == HTTPStatus.BAD_REQUEST
    assert not stored.exists()


def test_the_key_status_never_holds_a_key(wiiu):
    client, _ = wiiu
    disc_key = os.urandom(KEY_BYTES)
    client.post("/api/keys/wiiu_common_key", files={"file": ("key.bin", COMMON_KEY)})
    client.post("/api/keys/wiiu_keys", files={"file": ("keys.txt", disc_key.hex().encode())})
    status = client.get("/api/keys")
    assert status.json()["wiiu_common_key"] is True and status.json()["wiiu_keys"] == 1
    for key in (COMMON_KEY, disc_key):
        assert key.hex() not in status.text.lower()
        assert key.hex().upper() not in status.text
    assert all(isinstance(v, bool | int | None) for v in status.json().values())


# The set's keys folder: left out of the listing, offered as keys.txt -------------------


def test_the_keys_folder_is_left_out_of_the_set(wiiu, settings):
    client, folder = wiiu
    zip_of(folder / "Game (USA).zip", {"Game (USA).wux": b"disc"})
    (folder / "Other (Europe).wua").write_bytes(b"title")
    keys = folder / "keys"
    keys.mkdir()
    (keys / "Game (USA).key").write_bytes(os.urandom(KEY_BYTES))
    zip_of(keys / "Other (Europe).zip", {"Other (Europe).key": os.urandom(KEY_BYTES)})
    (keys / "readme.md").write_text("keys")
    found = scanner.inventory(settings, folder, "wiiu", [])
    assert {(f.rel_path, f.kind) for f in found} == {
        ("Game (USA).zip", "archive"),
        ("Other (Europe).wua", "rom"),
    }
    client.post("/api/folders/wiiu/check")
    finished(client, "wiiu")
    detail = client.get("/api/folders/wiiu").json()
    assert detail["unsupported"] == [] and detail["others"] == []
    rows = client.get("/api/folders/wiiu/conversion").json()["rows"]
    assert sorted(r["rel_path"] for r in rows) == ["Game (USA).zip", "Other (Europe).wua"]
    assert {r["rel_path"]: r["status"] for r in rows}["Other (Europe).wua"] == "done"


def test_the_set_keys_download_as_keys_txt(wiiu, settings):
    client, folder = wiiu
    keys = folder / "keys"
    keys.mkdir()
    zipped, bare = os.urandom(KEY_BYTES), os.urandom(KEY_BYTES)
    zip_of(keys / "B Game (Europe).zip", {"B Game (Europe).key": zipped})
    (keys / "A Game (USA).key").write_bytes(bare)
    (keys / "C Broken.key").write_bytes(os.urandom(KEY_BYTES + 1))
    got = client.get("/api/folders/wiiu/wiiu-keys.txt")
    assert got.status_code == HTTPStatus.OK
    assert got.headers["content-type"].startswith("text/plain")
    assert 'filename="keys.txt"' in got.headers["content-disposition"]
    assert got.text.splitlines() == [
        settings.wiiu_keys.export_header,
        f"{bare.hex()}  # A Game (USA)",
        f"{zipped.hex()}  # B Game (Europe)",
    ]
    # Cemu reads the file back as the same keys.
    assert disc_keys.parse_keys_txt(got.text, settings.wiiu_keys) == [bare, zipped]


def test_only_sets_with_disc_keys_offer_keys_txt(wiiu):
    client, _ = wiiu
    assert client.get("/api/folders/nes/wiiu-keys.txt").status_code == HTTPStatus.NOT_FOUND
    assert client.get("/api/folders/none/wiiu-keys.txt").status_code == HTTPStatus.NOT_FOUND
    # A Wii U set without a keys folder yet: only the first line.
    assert client.get("/api/folders/wiiu/wiiu-keys.txt").text.count("\n") == 1


def test_the_conversion_page_reports_the_keys_folder(wiiu):
    client, folder = wiiu

    def keys_folder(label):
        return client.get(f"/api/folders/{label}/conversion").json()["keys_folder"]

    assert keys_folder("wiiu") == {"name": "keys", "present": False, "keys": 0}
    assert keys_folder("nes") is None
    keys = folder / "keys"
    keys.mkdir()
    assert keys_folder("wiiu") == {"name": "keys", "present": True, "keys": 0}
    (keys / "A Game (USA).key").write_bytes(os.urandom(KEY_BYTES))
    zip_of(keys / "B Game (Europe).zip", {"B Game (Europe).key": os.urandom(KEY_BYTES)})
    (keys / "C Broken.key").write_bytes(os.urandom(KEY_BYTES + 1))
    assert keys_folder("wiiu") == {"name": "keys", "present": True, "keys": 2}
