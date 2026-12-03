-- The disc a file was made from (a Wii U .wua, from its .wux): the whole disc's size, CRC32,
-- MD5 and SHA-1, recorded when the conversion settled. igir cannot read a .wua, so a scan
-- matches these against the DATs. Written only by a conversion, never by a scan; follows the
-- file through renames and moves. No foreign key, so it outlives rescans.
CREATE TABLE disc_checksum (
    folder_label  TEXT NOT NULL,
    rel_path      TEXT NOT NULL,
    size          INTEGER NOT NULL,
    crc32         TEXT NOT NULL,
    md5           TEXT NOT NULL,
    sha1          TEXT NOT NULL,
    PRIMARY KEY (folder_label, rel_path)
);

CREATE TRIGGER disc_checksum_change_insert AFTER INSERT ON disc_checksum BEGIN
    INSERT INTO folder_change (folder_label, n) VALUES (NEW.folder_label, 1) ON CONFLICT (folder_label) DO UPDATE SET n = n + 1;
END;
CREATE TRIGGER disc_checksum_change_update AFTER UPDATE ON disc_checksum BEGIN
    INSERT INTO folder_change (folder_label, n) VALUES (OLD.folder_label, 1) ON CONFLICT (folder_label) DO UPDATE SET n = n + 1;
    INSERT INTO folder_change (folder_label, n) VALUES (NEW.folder_label, 1) ON CONFLICT (folder_label) DO UPDATE SET n = n + 1;
END;
CREATE TRIGGER disc_checksum_change_delete AFTER DELETE ON disc_checksum BEGIN
    INSERT INTO folder_change (folder_label, n) VALUES (OLD.folder_label, 1) ON CONFLICT (folder_label) DO UPDATE SET n = n + 1;
END;
