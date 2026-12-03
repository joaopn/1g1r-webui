-- The Wii U list: one row per disc the app converted to a .wua. The disc's size, CRC32, MD5
-- and SHA-1 (what Redump's DAT lists), the folder checksum of the decrypted game folder, and
-- the .wua's size and SHA-1. A scan finds a .wua's disc here, by the .wua's own checksum or
-- by its folder checksum. The list belongs to the app, not to a set: no folder, no path.
CREATE TABLE wiiu_list (
    folder_sha1  TEXT NOT NULL PRIMARY KEY,
    disc_size    INTEGER NOT NULL,
    disc_crc32   TEXT NOT NULL,
    disc_md5     TEXT NOT NULL,
    disc_sha1    TEXT NOT NULL,
    wua_size     INTEGER NOT NULL,
    wua_sha1     TEXT NOT NULL
);

CREATE INDEX wiiu_list_wua ON wiiu_list (wua_size, wua_sha1);
