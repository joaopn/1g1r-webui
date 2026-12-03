import hashlib
import io
import zipfile
import zlib

import pytest

from g1r import wiiu
from tests.wiiu_disc import build, to_wux


@pytest.fixture
def config(make_settings):
    return make_settings().wiiu


@pytest.fixture
def disc(config):
    return build(config)


def reader_of(data: bytes, config) -> wiiu.WuxReader:
    return wiiu.WuxReader(io.BytesIO(data), config)


def written(root) -> tuple[dict[str, bytes], set[str]]:
    files = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    dirs = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_dir()}
    return files, dirs


def flipped(image: bytes, at: int) -> bytes:
    broken = bytearray(image)
    broken[at] ^= 1
    return bytes(broken)


def test_the_game_partition_decrypts_to_the_files_it_holds(config, disc, tmp_path):
    wux = to_wux(disc.image, config)
    # Zero and repeated sectors are stored once (after a one-sector header and table).
    size = config.sector_bytes
    sectors = [disc.image[at : at + size] for at in range(0, len(disc.image), size)]
    assert len(set(sectors)) < len(sectors) - 2
    assert len(wux) == size + len(set(sectors)) * size
    out = tmp_path / "game"
    info = wiiu.decrypt_game(reader_of(wux, config), disc.disc_key, disc.common_key, out)
    assert info == wiiu.TitleInfo(disc.title_id, disc.version)
    files, dirs = written(out)
    assert files == disc.files
    assert dirs == disc.dirs
    assert f'<title_id type="hexBinary" length="8">{disc.title_id.upper()}' in (
        files["meta/meta.xml"].decode()
    )


def test_progress_reaches_the_whole_game(config, disc, tmp_path):
    seen = []
    reader = reader_of(to_wux(disc.image, config), config)
    wiiu.decrypt_game(
        reader, disc.disc_key, disc.common_key, tmp_path / "game", lambda *a: seen.append(a)
    )
    assert seen and seen[-1][0] == seen[-1][1]


def test_disc_digests_are_those_of_the_uncompressed_image(config, disc):
    seen = []
    reader = reader_of(to_wux(disc.image, config), config)
    found = wiiu.disc_digests(reader, lambda *a: seen.append(a))
    assert found == wiiu.DiscDigests(
        size=len(disc.image),
        crc32=f"{zlib.crc32(disc.image):08x}",
        md5=hashlib.md5(disc.image).hexdigest(),
        sha1=hashlib.sha1(disc.image).hexdigest(),
    )
    assert seen[-1] == (len(disc.image), len(disc.image))


def test_digests_of_a_disc_not_a_whole_number_of_sectors(config, disc):
    image = disc.image[: -config.sector_bytes // 2]
    found = wiiu.disc_digests(reader_of(to_wux(image, config), config))
    assert (found.size, found.sha1) == (len(image), hashlib.sha1(image).hexdigest())


def test_a_disc_key_is_tested_against_the_partition_table(config, disc):
    reader = reader_of(to_wux(disc.image, config), config)
    assert wiiu.key_opens(reader, disc.disc_key)
    assert not wiiu.key_opens(reader, disc.common_key)
    assert not wiiu.key_opens(reader, b"short")


def test_a_wrong_disc_key_is_named(config, disc, tmp_path):
    reader = reader_of(to_wux(disc.image, config), config)
    out = tmp_path / "game"
    with pytest.raises(wiiu.WiiUError, match="disc key is wrong"):
        wiiu.decrypt_game(reader, disc.common_key, disc.common_key, out)
    assert not out.exists()


def test_a_wrong_common_key_is_named(config, disc, tmp_path):
    reader = reader_of(to_wux(disc.image, config), config)
    out = tmp_path / "game"
    with pytest.raises(wiiu.WiiUError, match="common key is wrong") as raised:
        wiiu.decrypt_game(reader, disc.disc_key, disc.disc_key, out)
    assert disc.disc_key.hex() not in str(raised.value)
    assert not out.exists()


@pytest.mark.parametrize("where", ["plain", "hashed"])
def test_a_damaged_content_names_its_file_and_leaves_nothing(config, disc, tmp_path, where):
    at, name = (
        (disc.plain_at, disc.plain_file) if where == "plain" else (disc.hashed_at, disc.hashed_file)
    )
    reader = reader_of(to_wux(flipped(disc.image, at), config), config)
    out = tmp_path / "game"
    with pytest.raises(wiiu.WiiUError, match=f"^{name} does not match its hash: .*bad dump"):
        wiiu.decrypt_game(reader, disc.disc_key, disc.common_key, out)
    assert not out.exists()


def test_a_cut_wux_is_refused(config, disc, tmp_path):
    wux = to_wux(disc.image, config)
    reader = reader_of(wux[: -config.sector_bytes], config)
    with pytest.raises(wiiu.WiiUError, match="cut short"):
        wiiu.disc_digests(reader)
    with pytest.raises(wiiu.WiiUError, match="not a WUX"):
        reader_of(disc.image, config)


def test_a_wux_inside_a_zip_is_read_in_place(config, disc, tmp_path):
    archive = tmp_path / "game.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("game.wux", to_wux(disc.image, config))
    out = tmp_path / "game"
    with zipfile.ZipFile(archive) as z, z.open("game.wux") as member:
        reader = wiiu.WuxReader(member, config)
        assert wiiu.key_opens(reader, disc.disc_key)
        info = wiiu.decrypt_game(reader, disc.disc_key, disc.common_key, out)
        assert wiiu.disc_digests(reader).sha1 == hashlib.sha1(disc.image).hexdigest()
    assert info.title_id == disc.title_id
    assert written(out)[0] == disc.files
