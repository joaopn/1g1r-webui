"""The JSON API the web app talks to. Every route is read-only towards ROM folders."""

import csv
import hashlib
import io
import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from http import HTTPStatus
from typing import Annotated

import yaml
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from g1r import (
    automatch,
    conversion,
    dashboard,
    decrypt,
    disc_keys,
    discarded,
    filecache,
    grouping,
    hasheous,
    igir,
    journal,
    matching,
    mounts,
    nca,
    notifications,
    organize,
    renaming,
    scanner,
    statistics,
    titledb,
    titles,
    unmatched,
    updates,
)
from g1r.config import RANKING_CRITERIA, RankingConfig, RenameMode, Settings
from g1r.dat_registry import DatRegistry, RegistryError, name_style
from g1r.hasheous import SERVICE as HASHEOUS
from g1r.library import FolderEntry, Library, LibraryStore, PlatformDats
from g1r.ranking import LABELS as RANKING_LABELS

LOOKUP_LABELS = {HASHEOUS: "Hasheous"}

_LABEL_UNSAFE = re.compile(r"[^a-z0-9._-]+")


# The Wii U list download's columns, in order.
WIIU_LIST_COLUMNS = (
    "name",
    "disc_size",
    "disc_crc32",
    "disc_md5",
    "disc_sha1",
    "folder_sha1",
    "wua_size",
    "wua_sha1",
)


def suggest_label(path: str) -> str:
    name = path.rstrip("/").rsplit("/", 1)[-1].lower()
    return _LABEL_UNSAFE.sub("-", name).strip("-._")


class BatchError(Exception):
    """Some rows of a batch were refused: (path, reason) each."""

    def __init__(self, problems: list[tuple[str, str]]):
        super().__init__(f"{len(problems)} rows refused")
        self.problems = problems


def bad_request(message: str) -> HTTPException:
    return HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail=message)


def not_found(message: str = "not found") -> HTTPException:
    return HTTPException(status_code=HTTPStatus.NOT_FOUND, detail=message)


# Request bodies --------------------------------------------------------------------


class NewFolder(BaseModel):
    platform: str
    mount: str
    path: str
    label: str = ""


class NewSet(BaseModel):
    path: str
    platform: str
    label: str


class NewSets(BaseModel):
    mount: str
    sets: list[NewSet]


class Hidden(BaseModel):
    hidden: bool


class AutoCheckSwitch(BaseModel):
    auto_check: bool


class ApplyScope(BaseModel):
    # One game, or the whole folder when None.
    group_key: str | None = None
    token: str | None = None


class ConvertScope(BaseModel):
    # Some files, or every proposed conversion when None.
    rel_paths: list[str] | None = None
    token: str | None = None
    # Typed folder label; needed when the plan deletes originals.
    confirm: str | None = None


class UnmatchedScope(BaseModel):
    rel_paths: list[str]
    # Delete for good (guarded) instead of moving to discarded/<label>/manual/.
    delete: bool = False
    token: str | None = None
    confirm: str | None = None


class SetAsideScope(BaseModel):
    # Flagged or unsupported files to move to discarded/<label>/manual/.
    rel_paths: list[str]
    token: str | None = None
    confirm: str | None = None


class Guarded(BaseModel):
    token: str | None = None
    confirm: str | None = None


class RestoreScope(BaseModel):
    operation_ids: list[int] | None = None
    group_key: str | None = None


class KeepChoice(BaseModel):
    group_key: str
    rel_path: str | None


class UpdateKeep(BaseModel):
    rel_paths: list[str]
    keep: bool


class UpdatesScope(BaseModel):
    # Proposed older updates to move to discarded/<label>/updates/; None = every one.
    rel_paths: list[str] | None = None
    token: str | None = None
    confirm: str | None = None


class RenameScope(BaseModel):
    # Files to rename (or give back their names); None = every one proposed (or renamed).
    rel_paths: list[str] | None = None
    token: str | None = None
    confirm: str | None = None


class OrganizeScope(BaseModel):
    # Files to move to their game's folders (or back); None = every one proposed (or moved).
    rel_paths: list[str] | None = None
    token: str | None = None
    confirm: str | None = None


class RenameTemplateChoice(BaseModel):
    # None: back to the one renaming gives every set.
    template: str | None = None


class RenameModeChoice(BaseModel):
    mode: RenameMode


class LeaveAlone(BaseModel):
    group_key: str
    left: bool


class ConversionOptions(BaseModel):
    delete_originals: bool


class Assignment(BaseModel):
    rel_path: str
    game_name: str | None


class Assignments(BaseModel):
    assignments: list[Assignment]


class Lookups(BaseModel):
    hasheous: bool | None = None


class Targets(BaseModel):
    targets: dict[str, str]


class Ignored(BaseModel):
    # None: back to the configured default patterns.
    patterns: list[str] | None = None
    files: list[str] = Field(default_factory=list)


class JobLimit(BaseModel):
    # None: back to the configured default.
    value: int | None = Field(default=None, gt=0)


class IgirThreads(BaseModel):
    # None: igir's own.
    value: int | None = Field(default=None, gt=0)


class ActiveVersion(BaseModel):
    version_id: int


class Pinned(BaseModel):
    pinned: bool
    # The source whose active DAT is pinned; empty: the platform's first DAT.
    source: str = ""


class DatOrder(BaseModel):
    # None: back to the default order.
    order: list[str] | None
    off: list[str] = []


class GlobalOff(BaseModel):
    off: list[str]


class FolderRanking(BaseModel):
    ranking: RankingConfig | None


# Serialisers -------------------------------------------------------------------------


def row_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def game_dict(
    game: matching.GameRow,
    dats: dict[str, dict] | None = None,
    details: Callable[[grouping.Version], titledb.Title | None] | None = None,
) -> dict:
    """`dats`: sha1 -> what to say about that DAT (`dat_names`); `details`: what titledb
    says about a version identified by title ID."""
    dats = dats or {}
    # Title IDs: the table lists base files; updates and DLC are the Updates & DLC tab's.
    shown = matching.ranked_rows(game)
    extras = [r for r in game.rows if r.version.role and not r.discarded and r not in shown]
    known = {row.version.rel_path: details(row.version) if details else None for row in shown}
    nothing = titledb.Title("", None, None, (), "")
    return {
        "key": game.group.key,
        "name": game.group.name,
        "source": game.group.source,
        "status": game.status,
        "reason": game.reason,
        "kept": game.kept.version.rel_path if game.kept else None,
        "candidates": sorted(game.candidates),
        "versions": [
            {
                "rel_path": row.version.rel_path,
                "game_name": row.version.game_name,
                "title": row.version.title or row.version.game_name,
                "method": row.version.method,
                # The DAT that identified it: its source and version.
                "dat": dats.get(row.version.dat_sha1),
                "probability": row.probability,
                "regions": list(row.version.parsed.regions),
                # A titledb entry's languages, else those its name gives.
                "languages": list(
                    (known[row.version.rel_path] or nothing).languages
                    or row.version.parsed.languages
                ),
                "publisher": (known[row.version.rel_path] or nothing).publisher,
                "release": (known[row.version.rel_path] or nothing).release,
                "revision": row.version.parsed.revision,
                "prerelease": row.version.parsed.prerelease,
                "rerelease": row.version.parsed.rerelease,
                "tags": list(row.version.parsed.other_tags),
                "size": row.size,
                "keep": row.keep,
                "operation": row.operation,
                "discarded": row.discarded,
                "identical": row.identical,
                # "incomplete": its DAT lists fewer ROMs for the game than another DAT.
                "notes": row.notes + (["incomplete"] if row.version.incomplete else []),
                "role": row.version.role or None,
                "discard_reason": row.discard_reason if row.operation else None,
            }
            for row in shown
        ],
        "extras": {
            "updates": sum(1 for r in extras if r.version.role == titles.UPDATE),
            "dlc": sum(1 for r in extras if r.version.role == titles.DLC),
        },
    }


def build_router(
    settings: Settings,
    store: LibraryStore,
    registry: DatRegistry,
    get_db: Callable,
) -> APIRouter:
    router = APIRouter()
    platforms = settings.platforms.enabled_profiles()
    label_pattern = re.compile(settings.folders.label_pattern)
    Conn = Annotated[sqlite3.Connection, Depends(get_db)]

    def folder_or_404(label: str) -> FolderEntry:
        folder = store.load().folder(label)
        if folder is None:
            raise not_found(f"no folder {label!r}")
        return folder

    def folder_info(library: Library, folder: FolderEntry) -> dict:
        mount = next((m for m in mounts.list_mounts(settings) if m.id == folder.mount), None)
        location = None
        if mount is not None:
            location = str(mount.root / folder.path) if folder.path else str(mount.root)
        return {
            "label": folder.label,
            "platform": folder.platform,
            "mount": folder.mount,
            "path": folder.path,
            "location": location,
            "on_main_mount": folder.mount == mounts.MAIN_MOUNT,
            "target": store.target_for(library, folder.platform),
            "discarded_to": f"{settings.paths.discarded_root}/{folder.label}/",
            "delete_originals": folder.delete_originals,
            "hidden": folder.hidden,
            # Checked for new files on its own (Settings -> Advanced sets how often).
            "auto_check": folder.auto_check,
            "ignored_patterns": store.ignored_patterns(folder),
            "ignored_patterns_default": folder.ignored_patterns is None,
            "ignored_files": folder.ignored_files,
            # Identified by title ID (Switch): the set has an Updates tab.
            "title_ids": title_ids(folder.platform),
            # The Rename tab's naming template, and those the platform offers.
            "rename_template": store.rename_template(library, folder),
            "rename_templates": settings.rename_templates(folder.platform),
        }

    def parts_of(folder: FolderEntry) -> frozenset[str]:
        return frozenset(e.lower() for e in platforms[folder.platform].part_extensions)

    def waiting_of(library: Library, folder: FolderEntry, conn) -> frozenset[str]:
        """Files a conversion is proposed for: neither versions nor unmatched until converted
        (maintainer, 2026-10-21: conversion first, then 1G1R)."""
        return frozenset(conversion.waiting(conversion_rows(library, folder, conn)))

    def produces(
        library: Library, folder: FolderEntry, conn, waiting: frozenset[str] | None = None
    ) -> matching.FolderView:
        """The folder's platform as the 1G1R table sees it; names read as its active DAT's."""
        dats = tuple(
            (v["sha1"], name_style(v))
            for v in registry.active_versions(conn, library, folder.platform)
        )
        target = settings.platforms.targets[store.target_for(library, folder.platform)]
        profile = platforms[folder.platform]
        return matching.FolderView(
            target.produces,
            parts_of(folder),
            profile.names_from,
            profile.title_ids,
            dats,
            waiting_of(library, folder, conn) if waiting is None else waiting,
        )

    def dat_names(conn) -> dict[str, dict]:
        """Every stored DAT by sha1: its source, short and full, and its version."""
        found = {}
        for row in conn.execute("SELECT sha1, source, version, header_name FROM dat_version"):
            source = settings.dats.sources.get(row["source"])
            short = source.short_label if source else row["source"]
            if registry.is_titledb(row["source"]):
                short = titledb.label(settings.titledb, row["source"])
            found[row["sha1"]] = {
                "source": row["source"],
                "label": short,
                "source_label": source.label if source else short,
                "version": row["version"],
                "header_name": row["header_name"],
            }
        return found

    def entry_label(entry: str) -> str:
        source = settings.dats.sources.get(entry)
        if registry.is_titledb(entry):
            return titledb.label(settings.titledb, entry)
        return source.label if source else LOOKUP_LABELS.get(entry, entry)

    def title_details(conn) -> Callable[[grouping.Version], titledb.Title | None]:
        """What the titledb file that named a version says about its title ID (an update:
        its base game's entry, when the file lists no entry of its own)."""
        config = settings.title_ids

        def details(version: grouping.Version) -> titledb.Title | None:
            if config is None or version.method != scanner.METHOD_TITLE_ID:
                return None
            if not version.dat_sha1:
                return None
            title = titles.from_name(version.game_name, config)
            dat = matching.load_dat(settings, conn, version.dat_sha1)
            if title is None or dat is None:
                return None
            ids = [titles.hex_id(title.title_id, config)]
            if title.role(config) == titles.UPDATE:
                ids.append(titles.hex_id(title.app_id(config), config))
            return titledb.lookup([titledb.index(version.dat_sha1, dat)], *ids)

        return details

    def own_order(library: Library, platform: str) -> bool:
        dats = library.dats.get(platform)
        return dats is not None and dats.order is not None

    def dat_order(conn, library: Library, platform: str) -> list[dict]:
        """The platform's identification order: each source's active DAT, and the online
        lookups, with whether each is on."""
        return [
            {
                "id": e.id,
                "label": entry_label(e.id),
                "on": e.on,
                # Switched off on this platform / on every platform (Which DATs to use?).
                "own_off": e.id in library.dats.get(platform, PlatformDats()).off,
                "global_off": registry.globally_off(library, e.id),
                "lookup": e.lookup,
                "dat": row_dict(e.version),
                "pinned": bool(
                    e.version is not None and library.dats[platform].active[e.id].pinned
                ),
            }
            for e in registry.entries(conn, library, platform)
        ]

    def folder_on_disk(folder: FolderEntry):
        """The folder on disk, or None when it is not there."""
        try:
            root = mounts.resolve(settings, folder.mount, folder.path)
        except mounts.FolderPathError:
            return None
        return root if root.is_dir() else None

    def pending_of(
        library: Library, folder: FolderEntry, conn, waiting=None, games=None
    ) -> dict[str, str]:
        """Files with another operation pending, and which: a rename waits for it (the
        others can be renamed meanwhile)."""
        waiting = waiting_of(library, folder, conn) if waiting is None else waiting
        if games is None:
            games = matching.game_rows(
                settings,
                conn,
                folder.label,
                store.ranking_for(folder),
                produces(library, folder, conn, waiting),
            )
        pending = dict.fromkeys(waiting, renaming.CONVERT_FIRST)
        for game in games:
            for row in game.rows:
                if row.operation and row.discarded is None:
                    pending[row.version.rel_path] = renaming.DISCARD_FIRST
        if title_ids(folder.platform):
            kept = updates.keeps(conn, folder.label)
            for row in updates.rows(settings, folder.label, games, kept):
                if row.operation:
                    pending[row.rel_path] = renaming.DISCARD_FIRST
        return pending

    def rename_rows(
        library: Library, folder: FolderEntry, conn, pending: dict[str, str] | None = None
    ) -> list[renaming.RenameRow]:
        return renaming.rows(
            settings,
            conn,
            folder.label,
            store.rename_template(library, folder),
            pending_of(library, folder, conn) if pending is None else pending,
            parts_of(folder),
            game_names(library, folder, conn),
        )

    def game_names(library: Library, folder: FolderEntry, conn) -> renaming.GameName | None:
        """Title-ID sets: a game's name by its title ID from the platform's titledb files
        (read once asked: only a DLC's name needs it)."""
        if not title_ids(folder.platform):
            return None
        ordered: list[list[dict]] = []

        def name(title_id: str) -> str | None:
            if not ordered:
                ordered.append(registry.titledb_titles(conn, library, folder.platform))
            found = titledb.lookup(ordered[0], title_id)
            return found.name if found is not None else None

        return name

    def conversion_rows(library: Library, folder: FolderEntry, conn) -> list:
        target = settings.platforms.targets[store.target_for(library, folder.platform)]
        return conversion.rows(
            settings,
            conn,
            folder.label,
            folder.platform,
            target,
            delete_originals=folder.delete_originals,
            root=folder_on_disk(folder),
        )

    def makes_wua(profile) -> bool:
        """The platform is converted to .wua: each disc converted adds a Wii U list row."""
        return any(
            settings.platforms.targets[t].produces == settings.wiiu.archive_extension
            for t in profile.targets
        )

    # Meta ------------------------------------------------------------------------

    @router.get("/meta")
    def meta():
        return {
            "app": settings.app.model_dump(),
            "ui": {**settings.ui.model_dump(), "page_size": store.page_size(store.load())},
            "platforms": {
                pid: {
                    "name": p.name,
                    "short": p.short,
                    "kind": p.kind,
                    "dat_name": p.dat_name,
                    "rom_extensions": p.rom_extensions,
                    "targets": p.targets,
                    "default_target": p.default_target,
                    "decrypts": p.decrypts,
                    # The console keys its Conversion page offers to add.
                    "console_keys": p.console_keys,
                    # Its sets keep each disc's key in a subfolder (offered as keys.txt).
                    "disc_keys": p.disc_keys_dir is not None,
                    # Converted to .wua: its discs are in the Wii U list (a CSV download).
                    "wiiu_list": makes_wua(p),
                }
                for pid, p in platforms.items()
            },
            "targets": {k: v.model_dump() for k, v in settings.platforms.targets.items()},
            "archive_extensions": settings.platforms.archive_extensions,
            "dat_sources": {k: v.model_dump() for k, v in settings.dats.sources.items()},
            "titledb": {
                "label": settings.titledb.label,
                "short_label": settings.titledb.short_label,
                "website": settings.titledb.website,
                "entry_prefix": settings.titledb.entry_prefix,
                "featured": settings.titledb.featured,
            },
            "ranking": {
                "criteria": list(RANKING_CRITERIA),
                "labels": RANKING_LABELS,
                "default": settings.ranking.model_dump(),
            },
            "label_pattern": settings.folders.label_pattern,
            "discarded_root": str(settings.paths.discarded_root),
            "rename_templates": {
                k: v.model_dump(exclude={"format"}) for k, v in settings.rename.templates.items()
            },
        }

    # Folders -----------------------------------------------------------------------

    def default_download(platform: str) -> dict | None:
        """The first source the platform's DAT downloads from (as Settings → DATs lists them)."""
        sources = registry.downloads(platform) if platform in platforms else []
        if not sources:
            return None
        return {"source": sources[0], "label": settings.dats.sources[sources[0]].label}

    def title_ids(platform: str) -> bool:
        """The platform identifies by title ID, so a scan needs no DAT."""
        return platform in platforms and platforms[platform].title_ids

    # Home's figures per folder, kept with what they were computed from: the folder's and
    # the DATs' change counters, the library, the console keys and whether the folder is on
    # disk. Building them reads every file of the folder, so they are rebuilt only when one of
    # these moved. While a scan or run works on the folder, every file it finishes moves
    # them: they are then computed again at most every jobs.busy_card_refresh_seconds, or
    # Home's polling recomputes the whole set each second, and that work in this process
    # slowed a run deleting thousands of files many times over.
    # Label: (key, figures, time.monotonic() when computed).
    cards: dict[str, tuple[str, dict, float]] = {}
    cards_lock = threading.Lock()

    def update_counts(rows: list[updates.UpdateRow]) -> dict:
        found = [r for r in rows if r.role == titles.UPDATE]
        return {
            "total": len(found),
            "proposed": sum(1 for r in found if r.operation),
            "unknown": sum(1 for r in found if r.status == updates.STATUS_UNKNOWN),
            # Without a readable version (prod.keys read it).
            "unreadable": updates.unreadable(found),
            "dlc": len(rows) - len(found),
        }

    def card_key(conn, library_json: str, folder: FolderEntry) -> str:
        return json.dumps(
            [
                library_json,
                dashboard.changes(conn, folder.label),
                decrypt.key_files(settings),
                folder_on_disk(folder) is not None,
            ]
        )

    def card_figures(conn, library: Library, library_json: str, folder: FolderEntry) -> dict:
        key = card_key(conn, library_json, folder)
        with cards_lock:
            kept = cards.get(folder.label)
        if kept is not None:
            fresh_key, figures, computed = kept
            if fresh_key == key:
                return figures
            recent = time.monotonic() - computed < settings.jobs.busy_card_refresh_seconds
            if recent and journal.busy(conn, folder.label):
                return figures
        return fresh_card(conn, library, key, folder)[0]

    def fresh_card(
        conn, library: Library, key: str, folder: FolderEntry
    ) -> tuple[dict, list[matching.GameRow]]:
        """Compute a card's figures and keep them under `key`; also the set's games."""
        ranking = store.ranking_for(folder)
        converting = conversion_rows(library, folder, conn)
        waiting = frozenset(conversion.waiting(converting))
        games = matching.game_rows(
            settings, conn, folder.label, ranking, produces(library, folder, conn, waiting)
        )
        table = matching.table(settings, conn, folder.label, ranking, games=games)
        kept = updates.keeps(conn, folder.label)
        parts = parts_of(folder)
        figures = {
            "summary": scanner.folder_summary(conn, folder.label, parts, waiting),
            "counts": table.counts,
            "reclaim_bytes": table.reclaim_bytes,
            "conversion": conversion.counts(converting),
            "progress": dashboard.progress(
                scanner.rom_paths(conn, folder.label),
                games,
                converting,
                # Not scanned yet counts too: a Scan is how it gets matched.
                (
                    r["rel_path"]
                    for r in [
                        *scanner.unmatched_files(conn, folder.label, parts, waiting),
                        *scanner.unscanned_files(conn, folder.label, parts, waiting),
                    ]
                ),
            ),
            "updates": update_counts(updates.rows(settings, folder.label, games, kept))
            if title_ids(folder.platform)
            else None,
            "rename": {
                "template": store.rename_template(library, folder),
                **renaming.counts(
                    rename_rows(
                        library, folder, conn, pending_of(library, folder, conn, waiting, games)
                    )
                ),
            },
        }
        with cards_lock:
            cards[folder.label] = (key, figures, time.monotonic())
        return figures, games

    def changed_game(conn, folder: FolderEntry, group_key: str) -> dict:
        """One game after a choice on it. The set's games come from refreshing its Home
        card, so the card request that follows the choice finds them computed."""
        library = store.load()
        _, games = fresh_card(
            conn, library, card_key(conn, library.model_dump_json(), folder), folder
        )
        game = next((g for g in games if g.group.key == group_key), None)
        if game is None:
            raise not_found("no such game")
        return game_dict(game, dat_names(conn), title_details(conn))

    @router.get("/folders")
    def list_folders(conn: Conn):
        library = store.load()
        library_json = library.model_dump_json()
        # Cached by its modification time: no file read per request.
        prod_keys = nca.load_keys(settings) is not None
        result = []
        for folder in library.folders:
            figures = card_figures(conn, library, library_json, folder)
            info = folder_info(library, folder)
            scan = scanner.latest_scan(conn, folder.label)
            dat = registry.active_version(conn, library, folder.platform)
            last_scan = scanner.latest_scan(conn, folder.label, scanner.IDENTIFY)
            needed = dashboard.needs(
                scan,
                last_scan,
                dat,
                journal.last_conversion_end(conn, folder.label),
                figures["summary"]["unscanned"],
            )
            result.append(
                {
                    **info,
                    # The latest run of either kind (Check files or Scan), and the latest Scan.
                    "scan": scanner.scan_dict(scan),
                    "last_scan": scanner.scan_dict(last_scan),
                    "dat": row_dict(dat),
                    "summary": figures["summary"],
                    "dat_download": default_download(folder.platform) if dat is None else None,
                    "needs_dat": dat is None and not title_ids(folder.platform),
                    "needs_scan": needed is not None,
                    # Which button: "check" (Check files) or "identify" (Scan).
                    "needs": needed,
                    "counts": figures["counts"],
                    "reclaim_bytes": figures["reclaim_bytes"],
                    "conversion": figures["conversion"],
                    "progress": figures["progress"],
                    # Title-ID sets: their updates (the Updates tab), else None.
                    "updates": figures["updates"],
                    # The Rename tab: its template and how many files it proposes.
                    "rename": figures["rename"],
                    "discarded": discarded.totals(settings, folder.label),
                    "converting": journal.running_conversion(conn, folder.label),
                    # An apply or a restore runs: Home polls until it ends.
                    "running": journal.running(conn, folder.label),
                    "warnings": dashboard.warnings(
                        conn,
                        folder.label,
                        location=info["location"],
                        platform_short=(
                            platforms[folder.platform].short
                            if folder.platform in platforms
                            else folder.platform
                        ),
                        scan=scan,
                        dat=dat,
                        unmatched=figures["summary"]["unmatched"],
                        hasheous_offered=not library.lookups.hasheous,
                        unreadable_updates=(
                            figures["updates"]["unreadable"]
                            if figures["updates"] and not prod_keys
                            else 0
                        ),
                    ),
                }
            )
        return result

    def statistics_dats(conn, library: Library, folder: FolderEntry) -> dict[str, sqlite3.Row]:
        """The folder's platform's local DATs by source (switched-off ones too)."""
        return {
            e.id: e.version
            for e in registry.entries(conn, library, folder.platform)
            if e.version is not None and not e.titledb
        }

    def statistics_titledb(conn, library: Library, folder: FolderEntry) -> list[sqlite3.Row]:
        """The platform's titledb region files, in order (switched-off ones too): one
        Statistics source together."""
        return [
            e.version
            for e in registry.entries(conn, library, folder.platform)
            if e.version is not None and e.titledb
        ]

    def titledb_dat(versions: list[sqlite3.Row], total: int) -> dict:
        """The region files as one DAT of the Statistics page."""
        return {
            "sha1": "+".join(v["sha1"] for v in versions),
            "source": statistics.TITLEDB_SOURCE,
            "header_name": ", ".join(v["header_name"] for v in versions),
            "version": max((v["version"] or "" for v in versions), default="") or None,
            "game_count": total,
        }

    def titledb_counts(conn, folder: FolderEntry, versions: list[sqlite3.Row]):
        games = statistics.titledb_games(
            settings, [(v["sha1"], registry.load(v)) for v in versions]
        )
        have = statistics.titledb_identified(settings, conn, folder.label)
        return games, statistics.coverage(games, have)

    def statistics_games(folder: FolderEntry, version: sqlite3.Row) -> statistics.DatGames:
        return statistics.dat_games(
            settings,
            version["sha1"],
            registry.load(version),
            name_style(version),
            platforms[folder.platform].names_from,
        )

    def statistics_folder(conn, library: Library, folder: FolderEntry) -> dict:
        """The folder's row, as kept, or computed now when never computed. `stale`: its
        files, identities or DATs changed since."""
        dats = statistics_dats(conn, library, folder)
        named = statistics_titledb(conn, library, folder)
        sha1s = [v["sha1"] for v in [*dats.values(), *named]]
        current = statistics.fingerprint(settings, conn, folder.label, sha1s)
        kept = statistics.cached(conn, statistics.KIND_FOLDER, folder.label)
        if kept is None:
            have = statistics.identified(settings, conn, folder.label)
            summary = scanner.folder_summary(conn, folder.label, parts_of(folder))
            cells = {}
            for source, version in dats.items():
                covered, total, _ = statistics.coverage(statistics_games(folder, version), have)
                cells[source] = {"covered": covered, "total": total, "dat": row_dict(version)}
            if named:
                _, (covered, total, _) = titledb_counts(conn, folder, named)
                cells[statistics.TITLEDB_SOURCE] = {
                    "covered": covered,
                    "total": total,
                    "dat": titledb_dat(named, total),
                }
            value = {
                "roms": summary["roms"],
                "identified": summary["identified"],
                "coverage": cells,
            }
            kept = statistics.keep(conn, statistics.KIND_FOLDER, folder.label, current, value)
        return kept.value | {
            "label": folder.label,
            # Sizes are read live (cheap), not kept with the coverage figures.
            "bytes": scanner.folder_bytes(conn, folder.label),
            "discarded_bytes": discarded.totals(settings, folder.label)["bytes"],
            "platform": folder.platform,
            "platform_short": platforms[folder.platform].short,
            "computed_at": kept.computed_at,
            "stale": kept.fingerprint != current,
        }

    def statistics_features(conn, version: dict) -> dict:
        """What kind of data a DAT carries (kept by its SHA1: a DAT file never changes)."""
        sha1 = version["sha1"]
        kept = statistics.cached(conn, statistics.KIND_DAT, sha1)
        if kept is None:
            features = statistics.dat_features(registry.load(version))
            kept = statistics.keep(conn, statistics.KIND_DAT, sha1, sha1, features)
        return kept.value

    @router.get("/statistics")
    def get_statistics(conn: Conn):
        library = store.load()
        folders = [
            statistics_folder(conn, library, folder)
            for folder in library.folders
            if not folder.hidden and folder.platform in platforms
        ]
        local: dict[str, dict[str, dict]] = {}
        for folder in folders:
            for source, cell in folder["coverage"].items():
                local.setdefault(source, {})[cell["dat"]["sha1"]] = cell["dat"]
        sources = [
            {"id": sid, "label": source.label, "short_label": source.short_label}
            for sid, source in settings.dats.sources.items()
        ]
        titledb_config = settings.titledb
        sources.append(
            {
                "id": statistics.TITLEDB_SOURCE,
                "label": titledb_config.label,
                "short_label": titledb_config.short_label,
            }
        )
        dat_info = []
        for sid, source in settings.dats.sources.items():
            versions = list(local.get(sid, {}).values())
            features = [statistics_features(conn, v) for v in versions]
            dat_info.append(
                {
                    "id": sid,
                    "label": source.label,
                    "dats": len(versions),
                    "identification_only": source.identification_only,
                    "checksums": sorted({c for f in features for c in f["checksums"]}),
                    "categories": sorted({c for f in features for c in f["categories"]}),
                    "parent_clone": any(f["parent_clone"] for f in features),
                    "bios": any(f["bios"] for f in features),
                    "serials": any(f["serials"] for f in features),
                    "years": any(f["years"] for f in features),
                    "publishers": any(f["publishers"] for f in features),
                }
            )
        # titledb: each set's region files joined; the region files counted once each.
        region_files = {
            sha1 for sha1s in local.get(statistics.TITLEDB_SOURCE, {}) for sha1 in sha1s.split("+")
        }
        dat_info.append(
            {
                "id": statistics.TITLEDB_SOURCE,
                "label": titledb_config.label,
                "dats": len(region_files),
                "identification_only": False,
                "checksums": [],
                "categories": [titledb_config.game_category, titledb_config.demo_category],
                "parent_clone": False,
                "bios": False,
                # Its title IDs, shown as serials.
                "serials": True,
                "years": True,
                "publishers": True,
                "title_ids": True,
            }
        )
        return {
            "sources": sources,
            "folders": folders,
            "dat_info": dat_info,
            "rules": settings.statistics.model_dump(),
        }

    @router.post("/statistics/refresh")
    def refresh_statistics(conn: Conn):
        statistics.forget(conn)
        return get_statistics(conn)

    @router.get("/statistics/{label}/{source}/missing")
    def get_missing(label: str, source: str, conn: Conn):
        folder = folder_or_404(label)
        library = store.load()
        dats = statistics_dats(conn, library, folder)
        named = statistics_titledb(conn, library, folder)
        if source not in dats and not (source == statistics.TITLEDB_SOURCE and named):
            raise not_found(f"{label!r} has no {source!r} DAT")
        sha1s = [v["sha1"] for v in [*dats.values(), *named]]
        current = statistics.fingerprint(settings, conn, folder.label, sha1s)
        key = statistics.missing_key(label, source)
        kept = statistics.cached(conn, statistics.KIND_MISSING, key)
        if source == statistics.TITLEDB_SOURCE and (kept is None or kept.fingerprint != current):
            games, (covered, total, missing) = titledb_counts(conn, folder, named)
            value = {
                "dat": titledb_dat(named, total),
                "covered": covered,
                "total": total,
                "rows": statistics.missing_rows(settings, games, missing),
            }
            kept = statistics.keep(conn, statistics.KIND_MISSING, key, current, value)
        if kept is None or kept.fingerprint != current:
            version = dats[source]
            games = statistics_games(folder, version)
            have = statistics.identified(settings, conn, folder.label)
            covered, total, missing = statistics.coverage(games, have)
            value = {
                "dat": row_dict(version),
                "covered": covered,
                "total": total,
                "rows": statistics.missing_rows(settings, games, missing),
            }
            kept = statistics.keep(conn, statistics.KIND_MISSING, key, current, value)
        return kept.value

    @router.post("/folders", status_code=HTTPStatus.CREATED)
    def add_folder(body: NewFolder):
        if body.platform not in platforms:
            raise bad_request("Choose a supported platform.")
        try:
            relative = mounts.normalise_relative(body.path)
            mounts.check_new_folder(settings, body.mount, relative, store.load().folders)
        except mounts.FolderPathError as exc:
            raise bad_request(str(exc)) from exc
        label = body.label.strip() or suggest_label(relative)
        if not label_pattern.match(label):
            raise bad_request("The label may use lowercase letters, digits, '.', '_' and '-' only.")

        def change(library: Library) -> None:
            if library.folder(label):
                raise mounts.FolderPathError(f"the label {label!r} is already used")
            mounts.check_new_folder(settings, body.mount, relative, library.folders)
            library.folders.append(
                FolderEntry(label=label, platform=body.platform, mount=body.mount, path=relative)
            )

        try:
            library = store.update(change)
        except mounts.FolderPathError as exc:
            raise bad_request(str(exc)) from exc
        return folder_info(library, library.folder(label))

    @router.delete("/folders/{label}", status_code=HTTPStatus.NO_CONTENT)
    def remove_folder(label: str, conn: Conn):
        """The set leaves the library; no file is touched (discarded/<label>/ stays)."""
        folder_or_404(label)
        busy = journal.busy(conn, label)
        if busy:
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=busy)
        store.update(
            lambda lib: setattr(lib, "folders", [f for f in lib.folders if f.label != label])
        )
        filecache.forget(conn, label)
        statistics.forget(conn, label)
        igir.cache_path(settings, label).unlink(missing_ok=True)

    @router.put("/folders/{label}/hidden")
    def hide_folder(label: str, body: Hidden):
        folder_or_404(label)
        library = store.update(lambda lib: setattr(lib.folder(label), "hidden", body.hidden))
        return folder_info(library, library.folder(label))

    @router.put("/folders/{label}/auto-check")
    def save_auto_check(label: str, body: AutoCheckSwitch):
        folder_or_404(label)
        library = store.update(
            lambda lib: setattr(lib.folder(label), "auto_check", body.auto_check)
        )
        return folder_info(library, library.folder(label))

    # Sets from a folder of platform folders ------------------------------------------

    def unique_label(wanted: str, used: set[str]) -> str:
        label, n = wanted, 1
        while label in used:
            n += 1
            label = f"{wanted}-{n}"
        return label

    @router.get("/set-candidates")
    def set_candidates(mount: str = mounts.MAIN_MOUNT, path: str = ""):
        """Each subfolder of mount/path with the platform its name matches, a free label, and
        why it cannot be added when it cannot (already a set, or overlapping one)."""
        try:
            relative = mounts.normalise_relative(path)
            root = mounts.get_mount(settings, mount).root
            children = mounts.subdirectories(settings, mount, relative)
        except mounts.FolderPathError as exc:
            raise bad_request(str(exc)) from exc
        library = store.load()
        matcher = automatch.Matcher(platforms, settings.folders.unsupported_names)
        used = {f.label for f in library.folders}
        rows = []
        for name in children:
            child = f"{relative}/{name}" if relative else name
            found = matcher.match(name)
            try:
                target = mounts.check_new_folder(settings, mount, child, library.folders)
            except mounts.FolderPathError as exc:
                problem, items = str(exc), None
            else:
                problem = None
                items = sum(1 for e in target.iterdir() if not e.name.startswith("."))
            label = unique_label(suggest_label(child), used) if problem is None else ""
            used.add(label)
            rows.append(
                {
                    "name": name,
                    "path": child,
                    "platform": found.platform,
                    "note": found.note,
                    "label": label,
                    "problem": problem,
                    "items": items,
                }
            )
        return {
            "mount": mount,
            "path": relative,
            "location": str(root / relative) if relative else str(root),
            "rows": rows,
        }

    @router.post("/sets", status_code=HTTPStatus.CREATED)
    def add_sets(body: NewSets):
        """Add several sets at once: all of them, or none when any is refused."""

        def checked(library: Library) -> list[FolderEntry]:
            problems: list[tuple[str, str]] = []
            entries: list[FolderEntry] = []
            labels = {f.label for f in library.folders}
            for item in body.sets:
                try:
                    relative = mounts.normalise_relative(item.path)
                    label = item.label.strip() or suggest_label(relative)
                    if item.platform not in platforms:
                        raise mounts.FolderPathError("choose a supported platform")
                    if not label_pattern.match(label):
                        raise mounts.FolderPathError(
                            f"the label {label!r} may use lowercase letters, digits, "
                            "'.', '_' and '-' only"
                        )
                    if label in labels:
                        raise mounts.FolderPathError(f"the label {label!r} is already used")
                    # Earlier rows of this batch count as sets: no folder in two labels.
                    mounts.check_new_folder(
                        settings, body.mount, relative, [*library.folders, *entries]
                    )
                except mounts.FolderPathError as exc:
                    problems.append((item.path, str(exc)))
                    continue
                labels.add(label)
                entries.append(
                    FolderEntry(
                        label=label, platform=item.platform, mount=body.mount, path=relative
                    )
                )
            if problems:
                raise BatchError(problems)
            return entries

        if not body.sets:
            raise bad_request("choose at least one folder")
        added: list[str] = []

        def change(library: Library) -> None:
            entries = checked(library)
            library.folders.extend(entries)
            added.extend(e.label for e in entries)

        try:
            library = store.update(change)
        except BatchError as exc:
            detail = {
                "message": "nothing was added: some folders cannot be sets",
                "problems": [{"rel_path": p, "problem": text} for p, text in exc.problems],
            }
            raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail=detail) from exc
        return [folder_info(library, library.folder(label)) for label in added]

    @router.get("/folders/{label}")
    def folder_detail(label: str, conn: Conn):
        folder = folder_or_404(label)
        library = store.load()
        waiting = waiting_of(library, folder, conn)
        return {
            **folder_info(library, folder),
            "dat": row_dict(registry.active_version(conn, library, folder.platform)),
            "dat_order": dat_order(conn, library, folder.platform),
            "dat_order_own": own_order(library, folder.platform),
            "scan": scanner.scan_dict(scanner.latest_scan(conn, label)),
            "last_scan": scanner.scan_dict(scanner.latest_scan(conn, label, scanner.IDENTIFY)),
            "summary": scanner.folder_summary(conn, label, parts_of(folder), waiting),
            "unmatched": [
                dict(r) for r in scanner.unmatched_files(conn, label, parts_of(folder), waiting)
            ],
            # ROM files a conversion is proposed for: identified once converted.
            "convert_first": [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM folder_file WHERE folder_label = ? AND place = 'folder' "
                    "AND kind IN ('rom', 'archive') ORDER BY rel_path",
                    (label,),
                )
                if r["rel_path"] in waiting
            ],
            "others": [
                {
                    **dict(r),
                    "ignored_by": scanner.ignored_by(
                        r["rel_path"], store.ignored_patterns(folder), folder.ignored_files
                    ),
                }
                for r in scanner.other_files(conn, label)
            ],
            "unsupported": scanner.unsupported_files(
                conn,
                label,
                platforms[folder.platform].rom_extensions,
                platforms[folder.platform].romsets,
            ),
            "ranking": store.ranking_for(folder).model_dump(),
            "ranking_is_default": folder.ranking is None,
        }

    @router.get("/folders/{label}/discarded")
    def folder_discarded(label: str, conn: Conn):
        folder = folder_or_404(label)
        info = folder_info(store.load(), folder)
        operations = {op["destination"]: op["id"] for op in journal.active_discards(conn, label)}
        reasons = discarded.listing(settings, label, info["location"], operations)
        return {
            "root": str(discarded.folder_root(settings, label)),
            "files": sum(len(r.files) for r in reasons),
            "bytes": sum(r.bytes for r in reasons),
            "reasons": [asdict(r) | {"bytes": r.bytes} for r in reasons],
        }

    # Apply and restore -----------------------------------------------------------

    def folder_root(folder: FolderEntry):
        try:
            return mounts.resolve(settings, folder.mount, folder.path)
        except mounts.FolderPathError as exc:
            raise conflict(str(exc)) from exc

    def conflict(message: str, problems=None) -> HTTPException:
        detail = {
            "message": message,
            "problems": [{"rel_path": rel, "problem": text} for rel, text in problems or []],
        }
        return HTTPException(status_code=HTTPStatus.CONFLICT, detail=detail)

    def converted_first(conn, label: str) -> None:
        """1G1R waits while files are not in the target format (maintainer, 2026-10-22)."""
        folder = folder_or_404(label)
        left = len(waiting_of(store.load(), folder, conn))
        if left:
            raise conflict(f"convert or discard first: {left} files (Conversion tab)")

    def discard_plan(conn, label: str, group_key: str | None):
        folder = folder_or_404(label)
        games = matching.game_rows(
            settings, conn, label, store.ranking_for(folder), produces(store.load(), folder, conn)
        )
        if group_key is not None:
            games = [g for g in games if g.group.key == group_key]
            if not games:
                raise not_found("no such game")
        root = folder_root(folder)
        plan = journal.plan_discards(conn, label, root, games)
        problems = journal.preflight(plan, root, discarded.folder_root(settings, label))
        return plan, problems

    def move_dict(m: journal.Move) -> dict:
        return {
            "rel_path": m.rel_path,
            "group_key": m.group_key,
            "action": m.action,
            "source": str(m.source),
            "destination": str(m.destination) if m.destination else None,
            "size": m.size,
        }

    def convert_plan(conn, label: str, rel_paths: list[str] | None):
        folder = folder_or_404(label)
        rows = conversion_rows(store.load(), folder, conn)
        if rel_paths is not None:
            wanted = set(rel_paths)
            rows = [r for r in rows if r.rel_path in wanted]
            if len(rows) != len(wanted):
                raise not_found("some of these files are not in the folder")
        root = folder_root(folder)
        plan = journal.plan_conversions(conn, label, root, rows)
        problems = journal.preflight(plan, root, discarded.folder_root(settings, label))
        return plan, problems

    def conversion_dict(plan: list[journal.Move]) -> list[dict]:
        """One entry per conversion: its output, and where its original goes."""
        result = []
        for m in plan:
            if m.action == journal.CONVERT:
                result.append({"rel_path": m.rel_path, "output": m.paired_rel, "size": m.size})
            elif m.follows:
                entry = result[-1]
                entry["originals"] = entry.get("originals", 0) + 1
                entry.setdefault("original_to", str(m.destination) if m.destination else None)
        return result

    @router.post("/folders/{label}/apply/preview")
    def apply_preview(label: str, body: ApplyScope, conn: Conn):
        converted_first(conn, label)
        plan, problems = discard_plan(conn, label, body.group_key)
        return {
            "token": journal.token(plan),
            "moves": [move_dict(m) for m in plan],
            "bytes": sum(m.size for m in plan),
            "problems": [{"rel_path": r, "problem": p} for r, p in problems],
            "busy": journal.busy(conn, label),
        }

    @router.post("/folders/{label}/apply", status_code=HTTPStatus.ACCEPTED)
    def apply(label: str, body: ApplyScope, request: Request, conn: Conn):
        converted_first(conn, label)

        def check():
            plan, problems = discard_plan(conn, label, body.group_key)
            if journal.token(plan) != body.token:
                raise journal.PlanError("the plan changed since you reviewed it; look again")
            if problems:
                raise journal.PlanError(
                    "nothing was moved: some files are not as scanned", problems
                )
            if not plan:
                raise journal.PlanError("there is nothing to apply")
            return plan

        try:
            run_id = request.app.state.jobs.apply(
                conn, label, journal.APPLY, body.group_key or "", check
            )
        except journal.PlanError as exc:
            raise conflict(str(exc), exc.problems) from exc
        return journal.progress(conn, run_id)

    @router.post("/folders/{label}/convert/preview")
    def convert_preview(label: str, body: ConvertScope, conn: Conn):
        plan, problems = convert_plan(conn, label, body.rel_paths)
        return {
            "token": journal.token(plan),
            "conversions": conversion_dict(plan),
            "irreversible": len(journal.irreversible(plan)),
            "bytes": sum(m.size for m in plan if m.action == journal.CONVERT),
            "problems": [{"rel_path": r, "problem": p} for r, p in problems],
            "busy": journal.busy(conn, label),
        }

    @router.post("/folders/{label}/convert", status_code=HTTPStatus.ACCEPTED)
    def convert(label: str, body: ConvertScope, request: Request, conn: Conn):
        def check():
            plan, problems = convert_plan(conn, label, body.rel_paths)
            if journal.token(plan) != body.token:
                raise journal.PlanError("the plan changed since you reviewed it; look again")
            if problems:
                raise journal.PlanError(
                    "nothing was converted: some files are not as scanned", problems
                )
            if not plan:
                raise journal.PlanError("there is nothing to convert")
            if journal.irreversible(plan) and body.confirm != label:
                raise journal.PlanError(
                    f"this deletes originals for good: type the folder label {label!r} to confirm"
                )
            return plan

        try:
            run_id = request.app.state.jobs.apply(
                conn, label, journal.APPLY, journal.CONVERT, check
            )
        except journal.PlanError as exc:
            raise conflict(str(exc), exc.problems) from exc
        return journal.progress(conn, run_id)

    def step_dict(m: journal.Move) -> dict:
        return {
            "rel_path": m.rel_path,
            "size": m.size,
            "destination": str(m.destination) if m.destination else None,
            # A rename or a move to another folder of the set: its path there.
            "new_path": m.paired_rel if m.action == journal.RENAME else None,
        }

    def guarded_preview(conn, label: str, plan, problems) -> dict:
        return {
            "token": journal.token(plan),
            "files": [step_dict(m) for m in plan],
            "irreversible": len(journal.irreversible(plan)),
            "bytes": sum(m.size for m in plan),
            "problems": [{"rel_path": r, "problem": p} for r, p in problems],
            "busy": journal.busy(conn, label),
        }

    def start_guarded(
        request, conn, label, scope, body, make_plan, nothing, after=None, kind=journal.APPLY
    ):
        def check():
            plan, problems = make_plan()
            if journal.token(plan) != body.token:
                raise journal.PlanError("the plan changed since you reviewed it; look again")
            if problems:
                raise journal.PlanError(
                    "nothing was changed: some files are not as listed", problems
                )
            if not plan:
                raise journal.PlanError(nothing)
            if journal.irreversible(plan) and body.confirm != label:
                raise journal.PlanError(
                    f"this deletes files for good: type the folder label {label!r} to confirm"
                )
            return plan

        try:
            run_id = request.app.state.jobs.apply(conn, label, kind, scope, check, after)
        except journal.PlanError as exc:
            raise conflict(str(exc), exc.problems) from exc
        return journal.progress(conn, run_id)

    def unmatched_plan(conn, label: str, body: UnmatchedScope):
        folder = folder_or_404(label)
        root, gone = folder_root(folder), discarded.folder_root(settings, label)
        try:
            plan = journal.plan_unmatched(
                conn, label, root, gone, body.rel_paths, delete=body.delete, parts=parts_of(folder)
            )
        except journal.PlanError as exc:
            raise conflict(str(exc), exc.problems) from exc
        return plan, journal.preflight(plan, root, gone)

    @router.post("/folders/{label}/unmatched/preview")
    def unmatched_preview(label: str, body: UnmatchedScope, conn: Conn):
        return guarded_preview(conn, label, *unmatched_plan(conn, label, body))

    @router.post("/folders/{label}/unmatched", status_code=HTTPStatus.ACCEPTED)
    def unmatched_apply(label: str, body: UnmatchedScope, request: Request, conn: Conn):
        return start_guarded(
            request,
            conn,
            label,
            journal.SCOPE_UNMATCHED,
            body,
            lambda: unmatched_plan(conn, label, body),
            "there is nothing to move or delete",
        )

    def set_aside_plan(conn, label: str, body: SetAsideScope):
        folder = folder_or_404(label)
        root, gone = folder_root(folder), discarded.folder_root(settings, label)
        profile = platforms[folder.platform]
        eligible = {
            r.rel_path
            for r in conversion_rows(store.load(), folder, conn)
            if r.status == conversion.FLAGGED
        }
        eligible |= {
            f["rel_path"]
            for f in scanner.unsupported_files(conn, label, profile.rom_extensions, profile.romsets)
        }
        eligible |= journal.failed_conversions(conn, label)
        try:
            plan = journal.plan_set_aside(conn, label, root, gone, body.rel_paths, eligible)
        except journal.PlanError as exc:
            raise conflict(str(exc), exc.problems) from exc
        return plan, journal.preflight(plan, root, gone)

    @router.post("/folders/{label}/set-aside/preview")
    def set_aside_preview(label: str, body: SetAsideScope, conn: Conn):
        return guarded_preview(conn, label, *set_aside_plan(conn, label, body))

    @router.post("/folders/{label}/set-aside", status_code=HTTPStatus.ACCEPTED)
    def set_aside_apply(label: str, body: SetAsideScope, request: Request, conn: Conn):
        return start_guarded(
            request,
            conn,
            label,
            journal.SCOPE_SET_ASIDE,
            body,
            lambda: set_aside_plan(conn, label, body),
            "there is nothing to move",
        )

    # Updates (title-ID folders) ------------------------------------------------------

    def update_view(conn, label: str) -> tuple[list[updates.UpdateRow], list]:
        """The set's updates and DLC, and its games."""
        folder = folder_or_404(label)
        if not title_ids(folder.platform):
            raise not_found("this set has no updates: its platform has no title IDs")
        games = matching.game_rows(
            settings, conn, label, store.ranking_for(folder), produces(store.load(), folder, conn)
        )
        latest = registry.titledb_latest(folder.platform)
        rows = updates.rows(settings, label, games, updates.keeps(conn, label), latest)
        return rows, updates.games(settings, games, rows, latest)

    def update_rows(conn, label: str) -> list[updates.UpdateRow]:
        return update_view(conn, label)[0]

    def updates_dict(view: tuple[list[updates.UpdateRow], list]) -> dict:
        rows, games = view
        # Games whose newest update here is older than one titledb knows (not on Home:
        # the card's figures are not refreshed with titledb's versions).
        newer = sum(1 for r in rows if r.newer)
        return {
            "updates": [asdict(r) for r in rows],
            "games": [asdict(g) for g in games],
            "counts": update_counts(rows) | {"newer": newer},
        }

    @router.get("/folders/{label}/updates")
    def folder_updates(label: str, conn: Conn):
        return updates_dict(update_view(conn, label))

    @router.put("/folders/{label}/updates/keep")
    def keep_updates(label: str, body: UpdateKeep, conn: Conn):
        rows = {r.rel_path for r in update_rows(conn, label) if r.role == titles.UPDATE}
        if not set(body.rel_paths) <= rows:
            raise not_found("some of these files are not updates of this set")
        updates.set_keep(conn, label, body.rel_paths, body.keep)
        return updates_dict(update_view(conn, label))

    def updates_plan(conn, label: str, body: UpdatesScope):
        folder = folder_or_404(label)
        proposed = [r for r in update_rows(conn, label) if r.operation]
        if body.rel_paths is not None:
            wanted = set(body.rel_paths)
            if not wanted <= {r.rel_path for r in proposed}:
                raise conflict("some of these files are not proposed for discarded/ any more")
            proposed = [r for r in proposed if r.rel_path in wanted]
        root, gone = folder_root(folder), discarded.folder_root(settings, label)
        plan = journal.plan_moves(
            conn,
            label,
            root,
            [(r.rel_path, r.group_key, matching.REASON_UPDATES, r.operation) for r in proposed],
        )
        return plan, journal.preflight(plan, root, gone)

    @router.post("/folders/{label}/updates/discard/preview")
    def updates_preview(label: str, body: UpdatesScope, conn: Conn):
        converted_first(conn, label)
        return guarded_preview(conn, label, *updates_plan(conn, label, body))

    @router.post("/folders/{label}/updates/discard", status_code=HTTPStatus.ACCEPTED)
    def updates_apply(label: str, body: UpdatesScope, request: Request, conn: Conn):
        converted_first(conn, label)
        return start_guarded(
            request,
            conn,
            label,
            journal.SCOPE_UPDATES,
            body,
            lambda: updates_plan(conn, label, body),
            "there is no older update to move",
        )

    # Renames (the Rename tab) -------------------------------------------------------

    @router.get("/folders/{label}/rename")
    def folder_renames(label: str, conn: Conn):
        folder = folder_or_404(label)
        library = store.load()
        found = rename_rows(library, folder, conn)
        return {
            "template": store.rename_template(library, folder),
            "rows": [asdict(r) for r in found],
            "counts": renaming.counts(found),
        }

    @router.put("/folders/{label}/rename-template")
    def save_rename_template(label: str, body: RenameTemplateChoice):
        folder = folder_or_404(label)
        offered = settings.rename_templates(folder.platform)
        if body.template is not None and body.template not in offered:
            raise bad_request(f"{body.template!r} is not a naming template for {folder.platform!r}")

        def change(library: Library) -> None:
            # The one renaming gives it is no choice of its own: it follows the next switch.
            same = body.template == store.mode_template(library, folder.platform)
            library.folder(label).rename_template = None if same else body.template

        return folder_info(store.update(change), folder_or_404(label))

    def wanted_of(found: list, rel_paths: list[str] | None, gone: str) -> list:
        if rel_paths is None:
            return found
        wanted = set(rel_paths)
        if not wanted <= {r.rel_path for r in found}:
            raise conflict(gone)
        return [r for r in found if r.rel_path in wanted]

    def rename_plan(conn, label: str, body: RenameScope):
        folder = folder_or_404(label)
        proposed = [
            r for r in rename_rows(store.load(), folder, conn) if r.status == renaming.TO_RENAME
        ]
        proposed = wanted_of(
            proposed, body.rel_paths, "some of these files are not proposed any more"
        )
        root = folder_root(folder)
        plan = journal.plan_renames(conn, label, root, [(r.rel_path, r.new_path) for r in proposed])
        return plan, journal.preflight(plan, root, discarded.folder_root(settings, label))

    def revert_plan(conn, label: str, body: RenameScope):
        folder = folder_or_404(label)
        renamed = [r for r in rename_rows(store.load(), folder, conn) if r.original is not None]
        renamed = wanted_of(renamed, body.rel_paths, "some of these files were not renamed")
        root = folder_root(folder)
        plan = journal.plan_renames(conn, label, root, [(r.rel_path, r.original) for r in renamed])
        return plan, journal.preflight(plan, root, discarded.folder_root(settings, label))

    @router.post("/folders/{label}/rename/preview")
    def rename_preview(label: str, body: RenameScope, conn: Conn):
        return guarded_preview(conn, label, *rename_plan(conn, label, body))

    @router.post("/folders/{label}/rename", status_code=HTTPStatus.ACCEPTED)
    def rename_apply(label: str, body: RenameScope, request: Request, conn: Conn):
        return start_guarded(
            request,
            conn,
            label,
            journal.SCOPE_RENAME,
            body,
            lambda: rename_plan(conn, label, body),
            "there is nothing to rename",
        )

    @router.post("/folders/{label}/rename/revert/preview")
    def revert_preview(label: str, body: RenameScope, conn: Conn):
        return guarded_preview(conn, label, *revert_plan(conn, label, body))

    @router.post("/folders/{label}/rename/revert", status_code=HTTPStatus.ACCEPTED)
    def revert_apply(label: str, body: RenameScope, request: Request, conn: Conn):
        return start_guarded(
            request,
            conn,
            label,
            journal.SCOPE_RENAME,
            body,
            lambda: revert_plan(conn, label, body),
            "no file was renamed",
            kind=journal.RESTORE,
        )

    # Game folders (title-ID sets, optional) ---------------------------------------------

    def organize_rows(conn, label: str) -> list[organize.OrganizeRow]:
        folder = folder_or_404(label)
        if not title_ids(folder.platform):
            raise not_found("this set has no game folders: its platform has no title IDs")
        library = store.load()
        return organize.rows(
            settings,
            conn,
            label,
            pending_of(library, folder, conn),
            game_names(library, folder, conn),
        )

    @router.get("/folders/{label}/organize")
    def folder_organize(label: str, conn: Conn):
        found = organize_rows(conn, label)
        return {
            "rows": [asdict(r) for r in found],
            "counts": organize.counts(found),
            "subfolders": settings.organize.subfolders,
        }

    def organize_plan(conn, label: str, body: OrganizeScope):
        proposed = [r for r in organize_rows(conn, label) if r.status == organize.TO_MOVE]
        proposed = wanted_of(
            proposed, body.rel_paths, "some of these files are not proposed any more"
        )
        root = folder_root(folder_or_404(label))
        plan = journal.plan_renames(
            conn,
            label,
            root,
            [(r.rel_path, r.new_path) for r in proposed],
            journal.SCOPE_ORGANIZE,
        )
        return plan, journal.preflight(plan, root, discarded.folder_root(settings, label))

    def unorganize_plan(conn, label: str, body: OrganizeScope):
        moved = [r for r in organize_rows(conn, label) if r.original_dir is not None]
        moved = wanted_of(moved, body.rel_paths, "some of these files were not moved")
        root = folder_root(folder_or_404(label))
        plan = journal.plan_renames(
            conn, label, root, organize.back(moved, conn, label), journal.SCOPE_ORGANIZE
        )
        return plan, journal.preflight(plan, root, discarded.folder_root(settings, label))

    @router.post("/folders/{label}/organize/preview")
    def organize_preview(label: str, body: OrganizeScope, conn: Conn):
        return guarded_preview(conn, label, *organize_plan(conn, label, body))

    @router.post("/folders/{label}/organize", status_code=HTTPStatus.ACCEPTED)
    def organize_apply(label: str, body: OrganizeScope, request: Request, conn: Conn):
        return start_guarded(
            request,
            conn,
            label,
            journal.SCOPE_ORGANIZE,
            body,
            lambda: organize_plan(conn, label, body),
            "there is nothing to move",
        )

    @router.post("/folders/{label}/organize/revert/preview")
    def unorganize_preview(label: str, body: OrganizeScope, conn: Conn):
        return guarded_preview(conn, label, *unorganize_plan(conn, label, body))

    @router.post("/folders/{label}/organize/revert", status_code=HTTPStatus.ACCEPTED)
    def unorganize_apply(label: str, body: OrganizeScope, request: Request, conn: Conn):
        return start_guarded(
            request,
            conn,
            label,
            journal.SCOPE_ORGANIZE,
            body,
            lambda: unorganize_plan(conn, label, body),
            "no file was moved to a game folder",
            kind=journal.RESTORE,
        )

    def empty_plan(conn, label: str):
        folder = folder_or_404(label)
        gone = discarded.folder_root(settings, label)
        plan = journal.plan_empty(conn, label, gone, discarded.files_under(settings, label))
        return plan, journal.preflight(plan, folder_root(folder), gone)

    @router.post("/folders/{label}/discarded/empty/preview")
    def empty_preview(label: str, conn: Conn):
        return guarded_preview(conn, label, *empty_plan(conn, label))

    @router.post("/folders/{label}/discarded/empty", status_code=HTTPStatus.ACCEPTED)
    def empty_discarded(label: str, body: Guarded, request: Request, conn: Conn):
        root = discarded.folder_root(settings, label)
        return start_guarded(
            request,
            conn,
            label,
            journal.SCOPE_EMPTY,
            body,
            lambda: empty_plan(conn, label),
            "discarded/ is already empty",
            after=lambda: discarded.prune_empty(root),
        )

    def empty_all_plans(conn) -> tuple[list[tuple[str, list, list]], dict[str, str]]:
        """(label, plan, problems) of every set Statistics lists with files in discarded/, and
        the sets left alone because their folder cannot be found (label: why)."""
        library = store.load()
        plans, skipped = [], {}
        for folder in library.folders:
            if folder.hidden or folder.platform not in platforms:
                continue
            try:
                plan, problems = empty_plan(conn, folder.label)
            except HTTPException as exc:
                skipped[folder.label] = exc.detail["message"]
                continue
            if plan:
                plans.append((folder.label, plan, problems))
        return plans, skipped

    def empty_all_token(plans, skipped) -> str:
        # A skipped set is part of the plan: if it comes back, its files were never reviewed.
        digest = journal.token([m for _, plan, _ in plans for m in plan])
        return hashlib.sha1(f"{digest}\0{sorted(skipped)}".encode()).hexdigest()

    @router.post("/discarded/empty/preview")
    def empty_all_preview(conn: Conn):
        plans, skipped = empty_all_plans(conn)
        busy = [f"{label}: {r}" for label, _, _ in plans if (r := journal.busy(conn, label))]
        return {
            "token": empty_all_token(plans, skipped),
            "files": [
                {**step_dict(m), "rel_path": f"{label}/{m.rel_path}"}
                for label, plan, _ in plans
                for m in plan
            ],
            "irreversible": sum(len(journal.irreversible(plan)) for _, plan, _ in plans),
            "bytes": sum(m.size for _, plan, _ in plans for m in plan),
            "problems": [
                {"rel_path": f"{label}/{r}", "problem": p}
                for label, _, problems in plans
                for r, p in problems
            ],
            "busy": "; ".join(busy) or None,
            "confirm": settings.apply.empty_all_confirm,
            "skipped": [{"label": k, "reason": v} for k, v in skipped.items()],
        }

    @router.post("/discarded/empty", status_code=HTTPStatus.ACCEPTED)
    def empty_all(body: Guarded, request: Request, conn: Conn):
        """Empty discarded/ of every set at once: one guarded run per set, all checked first."""
        if body.confirm != settings.apply.empty_all_confirm:
            raise conflict(
                f"this deletes files for good: type {settings.apply.empty_all_confirm!r} to confirm"
            )
        plans, skipped = empty_all_plans(conn)
        if empty_all_token(plans, skipped) != body.token:
            raise conflict("the plan changed since you reviewed it; look again")
        if not plans:
            raise conflict("discarded/ is already empty")
        problems = [(f"{label}/{r}", p) for label, _, found in plans for r, p in found]
        if problems:
            raise conflict("nothing was changed: some files are not as listed", problems)
        busy = [f"{label}: {r}" for label, _, _ in plans if (r := journal.busy(conn, label))]
        if busy:
            raise conflict("; ".join(busy))
        runs = []
        for label, plan, _ in plans:
            # Each set's run re-plans under the lock and must still match the reviewed plan.
            guarded = Guarded(token=journal.token(plan), confirm=label)
            root = discarded.folder_root(settings, label)
            runs.append(
                start_guarded(
                    request,
                    conn,
                    label,
                    journal.SCOPE_EMPTY,
                    guarded,
                    lambda label=label: empty_plan(conn, label),
                    "discarded/ is already empty",
                    after=lambda root=root: discarded.prune_empty(root),
                )
            )
        return runs

    @router.post("/folders/{label}/restore", status_code=HTTPStatus.ACCEPTED)
    def restore(label: str, body: RestoreScope, request: Request, conn: Conn):
        folder = folder_or_404(label)

        def check():
            plan = journal.plan_restore(
                conn, label, operation_ids=body.operation_ids, group_key=body.group_key
            )
            if not plan:
                raise journal.PlanError("there is nothing to restore")
            problems = journal.preflight(
                plan, folder_root(folder), discarded.folder_root(settings, label), journal.RESTORE
            )
            if problems:
                raise journal.PlanError("nothing was restored", problems)
            return plan

        try:
            run_id = request.app.state.jobs.apply(
                conn, label, journal.RESTORE, body.group_key or "", check
            )
        except journal.PlanError as exc:
            raise conflict(str(exc), exc.problems) from exc
        return journal.progress(conn, run_id)

    @router.post("/folders/{label}/convert/stop", status_code=HTTPStatus.ACCEPTED)
    def stop_conversion(label: str, request: Request, conn: Conn):
        """No file starts; the ones under way are cut off and their output deleted."""
        folder_or_404(label)
        if not request.app.state.jobs.stop_conversion(conn, label):
            raise conflict("no conversion is running in this folder")
        return journal.latest_run(conn, label)

    @router.get("/folders/{label}/run")
    def run_status(label: str, conn: Conn):
        folder_or_404(label)
        return journal.latest_run(conn, label)

    @router.get("/folders/{label}/games")
    def folder_games(label: str, conn: Conn):
        folder = folder_or_404(label)
        games = matching.game_rows(
            settings, conn, label, store.ranking_for(folder), produces(store.load(), folder, conn)
        )
        names = dat_names(conn)
        details = title_details(conn)
        # A title-ID game without a base file is the Updates & DLC tab's.
        return [game_dict(g, names, details) for g in games if matching.ranked_rows(g)]

    @router.put("/folders/{label}/keep")
    def keep(label: str, body: KeepChoice, conn: Conn):
        folder = folder_or_404(label)
        matching.set_keep(conn, label, body.group_key, body.rel_path)
        return changed_game(conn, folder, body.group_key)

    @router.put("/folders/{label}/leave")
    def leave(label: str, body: LeaveAlone, conn: Conn):
        folder = folder_or_404(label)
        matching.set_left_alone(conn, label, body.group_key, body.left)
        return changed_game(conn, folder, body.group_key)

    @router.put("/folders/{label}/ranking")
    def save_ranking(label: str, body: FolderRanking):
        folder_or_404(label)
        store.update(lambda lib: setattr(lib.folder(label), "ranking", body.ranking))
        return store.ranking_for(store.load().folder(label)).model_dump()

    @router.put("/folders/{label}/ignored")
    def save_ignored(label: str, body: Ignored, request: Request, conn: Conn):
        """Save the folder's ignore list, then check its files so the change shows at once
        (`checking` false: a run is busy on the set; the next check or scan applies it)."""
        folder_or_404(label)
        patterns = None
        if body.patterns is not None:
            patterns = list(dict.fromkeys(p.strip() for p in body.patterns if p.strip()))
        files = list(dict.fromkeys(f.strip() for f in body.files if f.strip()))

        def change(library: Library) -> None:
            entry = library.folder(label)
            entry.ignored_patterns = patterns
            entry.ignored_files = files

        library = store.update(change)
        try:
            request.app.state.jobs.scan(conn, label, kind=scanner.CHECK)
            checking = True
        except scanner.ScanError:
            checking = False
        return {**folder_info(library, library.folder(label)), "checking": checking}

    # Conversion --------------------------------------------------------------------

    def keys_folder_of(folder: FolderEntry) -> dict | None:
        """The set's disc keys subfolder (name, whether it is there, keys found in it), or
        None when its platform keeps no disc keys."""
        name = settings.platforms.profiles[folder.platform].disc_keys_dir
        if name is None:
            return None
        try:
            root = mounts.resolve(settings, folder.mount, folder.path)
        except mounts.FolderPathError:
            return {"name": name, "present": False, "keys": 0}
        return {
            "name": name,
            "present": (root / name).is_dir(),
            "keys": len(disc_keys.set_keys(settings, folder.platform, root)),
        }

    @router.get("/folders/{label}/conversion")
    def folder_conversion(label: str, conn: Conn):
        folder = folder_or_404(label)
        found = conversion_rows(store.load(), folder, conn)
        return {
            "counts": conversion.counts(found),
            "rows": [asdict(r) for r in found],
            # Flagged, or failed in the last conversion: offered for discarded/ in one go.
            "cannot_convert": conversion.cannot_convert(
                found, journal.failed_conversions(conn, label)
            ),
            "keys_folder": keys_folder_of(folder),
        }

    @router.put("/folders/{label}/conversion")
    def save_conversion(label: str, body: ConversionOptions):
        folder_or_404(label)
        store.update(
            lambda lib: setattr(lib.folder(label), "delete_originals", body.delete_originals)
        )
        return folder_info(store.load(), store.load().folder(label))

    # Unmatched content -------------------------------------------------------------

    @router.get("/folders/{label}/unmatched")
    def folder_unmatched(label: str, conn: Conn):
        folder = folder_or_404(label)
        lookups = store.load().lookups
        return unmatched.rows(
            conn, label, lookups.hasheous, parts_of(folder), waiting_of(store.load(), folder, conn)
        )

    @router.put("/folders/{label}/assign")
    def assign(label: str, body: Assignment, conn: Conn):
        assign_all(conn, label, [body])
        return {"rel_path": body.rel_path, "game_name": body.game_name}

    @router.put("/folders/{label}/assign-many")
    def assign_many(label: str, body: Assignments, conn: Conn):
        assign_all(conn, label, body.assignments)
        return {"assigned": len(body.assignments)}

    def assign_all(conn, label: str, assignments: list[Assignment]) -> None:
        """Check every assignment, then store them all in one transaction (or none)."""
        folder = folder_or_404(label)
        names = {a.game_name for a in assignments if a.game_name is not None}
        dat_of: dict[str, str] = {}
        if names:
            # The first DAT, in the platform's order, listing each name.
            for version, dat in registry.load_all(conn, store.load(), folder.platform):
                for game in dat.games:
                    if game.name in names:
                        dat_of.setdefault(game.name, version["sha1"])
            missing = sorted(names - dat_of.keys())
            if missing:
                raise bad_request(f"Not an entry of this platform's DATs: {missing[0]}.")
            if scanner.latest_scan(conn, label) is None:
                raise bad_request("Scan the folder first.")
        known = {
            row[0]
            for row in conn.execute(
                "SELECT rel_path FROM folder_file WHERE folder_label = ?", (label,)
            )
        }
        unknown = [a.rel_path for a in assignments if a.rel_path not in known]
        if unknown:
            raise not_found(f"no such file in this folder's last scan: {unknown[0]}")
        unmatched.assign_many(
            conn,
            label,
            [
                (a.rel_path, a.game_name, dat_of.get(a.game_name, "") if a.game_name else "")
                for a in assignments
            ],
        )

    @router.get("/folders/{label}/dat-search")
    def dat_search(label: str, conn: Conn, q: str = ""):
        folder = folder_or_404(label)
        dats = [d for _, d in registry.load_all(conn, store.load(), folder.platform)]
        return unmatched.search(dats, q, settings.ui.dat_search_limit)

    # Scans -------------------------------------------------------------------------

    @router.post("/folders/{label}/scan", status_code=HTTPStatus.ACCEPTED)
    def start_scan(
        label: str,
        request: Request,
        conn: Conn,
        rematch: bool = False,
        full: bool = False,
    ):
        """Check the files, then identify those with nothing left to convert. A quick scan
        reads only new and changed files; `full` reads every file again. `rematch`: identify
        only the files not matched yet, against every DAT and lookup (lookups asked again)."""
        folder_or_404(label)
        try:
            request.app.state.jobs.scan(conn, label, rematch, full)
        except scanner.ScanError as exc:
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=str(exc)) from exc
        return scanner.scan_dict(scanner.latest_scan(conn, label))

    @router.post("/folders/{label}/check", status_code=HTTPStatus.ACCEPTED)
    def start_check(label: str, request: Request, conn: Conn):
        """Check files: list the folder and read what conversion needs, hashing nothing."""
        folder_or_404(label)
        try:
            request.app.state.jobs.scan(conn, label, kind=scanner.CHECK)
        except scanner.ScanError as exc:
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=str(exc)) from exc
        return scanner.scan_dict(scanner.latest_scan(conn, label))

    @router.get("/folders/{label}/scan")
    def scan_status(label: str, conn: Conn):
        folder_or_404(label)
        return scanner.scan_dict(scanner.latest_scan(conn, label))

    # Notifications -----------------------------------------------------------------

    @router.get("/notifications")
    def list_notifications(conn: Conn):
        return notifications.feed(conn, settings.ui.notifications.limit)

    @router.delete("/notifications", status_code=HTTPStatus.NO_CONTENT)
    def clear_notifications(conn: Conn):
        notifications.clear(conn)

    @router.delete("/notifications/{item_id}", status_code=HTTPStatus.NO_CONTENT)
    def dismiss_notification(item_id: str, conn: Conn):
        if notifications.parse_id(item_id) is None:
            raise not_found("no such notification")
        notifications.clear(conn, item_id)

    # Mounts ------------------------------------------------------------------------

    @router.get("/mounts")
    def list_mounts():
        return [{"id": m.id, "root": str(m.root)} for m in mounts.list_mounts(settings)]

    @router.get("/browse")
    def browse(mount: str = mounts.MAIN_MOUNT, path: str = ""):
        try:
            relative = mounts.normalise_relative(path)
            root = mounts.get_mount(settings, mount).root
            children = mounts.subdirectories(settings, mount, relative)
        except mounts.FolderPathError as exc:
            raise bad_request(str(exc)) from exc
        return {
            "mount": mount,
            "path": relative,
            "location": str(root / relative) if relative else str(root),
            "children": children,
            "suggested_label": suggest_label(relative) if relative else "",
        }

    # Settings ------------------------------------------------------------------------

    @router.get("/settings")
    def get_settings():
        library = store.load()
        return {
            "targets": {p: store.target_for(library, p) for p in platforms},
            # Custom: some set picked a template of its own.
            "rename": {"mode": store.rename_mode(library), "custom": store.rename_custom(library)},
            "lookups": library.lookups.model_dump(),
            "hasheous": {
                "site": settings.lookups.hasheous.site,
                "url": settings.lookups.hasheous.url,
                # Named like the platform's DAT: taken. The others: only a name a DAT lists.
                "sources": [
                    s.label
                    for s in settings.lookups.hasheous.sources.values()
                    if s.trust == hasheous.TRUST_SOURCE
                ],
                "other_sources": [
                    s.label
                    for s in settings.lookups.hasheous.sources.values()
                    if s.trust != hasheous.TRUST_SOURCE
                ],
                "not_found_ttl_days": settings.lookups.hasheous.not_found_ttl_days,
            },
            "fuzzy": settings.fuzzy.model_dump(),
            "parallel_scans": {
                "value": store.parallel_scans(library),
                "default": settings.jobs.scan_workers,
                "max": settings.jobs.max_scan_workers,
            },
            "parallel_conversions": {
                "value": store.parallel_conversions(library),
                "default": settings.jobs.conversion_workers,
                "max": settings.jobs.max_conversion_workers,
            },
            "page_size": {
                "value": store.page_size(library),
                "default": settings.ui.page_size,
                "max": settings.ui.max_page_size,
            },
            "auto_check_minutes": {
                "value": store.auto_check_minutes(library),
                "default": settings.jobs.auto_check.minutes,
                "max": settings.jobs.auto_check.max_minutes,
            },
            "igir_threads": {
                "value": store.igir_threads(library),
                "default_readers": settings.igir.default_reader_threads,
                "default_pool": settings.igir.default_pool_threads,
                "max": settings.igir.max_threads,
            },
            "effective_yaml": yaml.safe_dump(settings.model_dump(mode="json"), sort_keys=False),
            "library_file": str(settings.paths.library_path),
        }

    @router.put("/settings/lookups")
    def save_lookups(body: Lookups):
        def change(library: Library) -> None:
            if body.hasheous is not None:
                library.lookups.hasheous = body.hasheous

        store.update(change)
        return store.load().lookups.model_dump()

    @router.put("/settings/rename-mode")
    def save_rename_mode(body: RenameModeChoice):
        """Renaming for every set: each set's own template is dropped."""

        def change(library: Library) -> None:
            library.rename_mode = body.mode
            for folder in library.folders:
                folder.rename_template = None

        store.update(change)
        return get_settings()

    @router.put("/settings/targets")
    def save_targets(body: Targets):
        def change(library: Library) -> None:
            for platform, target in body.targets.items():
                if platform not in platforms or target not in platforms[platform].targets:
                    raise bad_request(f"{target!r} is not a target for {platform!r}")
                library.platform_targets[platform] = target

        store.update(change)
        return get_settings()

    @router.put("/settings/parallel-scans")
    def save_parallel_scans(body: JobLimit, request: Request):
        if body.value is not None and body.value > settings.jobs.max_scan_workers:
            raise bad_request(f"at most {settings.jobs.max_scan_workers} scans at a time")
        store.update(lambda lib: setattr(lib, "parallel_scans", body.value))
        request.app.state.jobs.limit_changed()
        return get_settings()

    @router.put("/settings/parallel-conversions")
    def save_parallel_conversions(body: JobLimit):
        if body.value is not None and body.value > settings.jobs.max_conversion_workers:
            raise bad_request(
                f"at most {settings.jobs.max_conversion_workers} conversions at a time"
            )
        store.update(lambda lib: setattr(lib, "parallel_conversions", body.value))
        return get_settings()

    @router.put("/settings/page-size")
    def save_page_size(body: JobLimit):
        if body.value is not None and body.value > settings.ui.max_page_size:
            raise bad_request(f"at most {settings.ui.max_page_size} rows per page")
        store.update(lambda lib: setattr(lib, "page_size", body.value))
        return get_settings()

    @router.put("/settings/auto-check")
    def save_auto_check_minutes(body: JobLimit):
        if body.value is not None and body.value > settings.jobs.auto_check.max_minutes:
            raise bad_request(f"at most {settings.jobs.auto_check.max_minutes} minutes")
        store.update(lambda lib: setattr(lib, "auto_check_minutes", body.value))
        return get_settings()

    @router.put("/settings/igir-threads")
    def save_igir_threads(body: IgirThreads):
        if body.value is not None and body.value > settings.igir.max_threads:
            raise bad_request(f"at most {settings.igir.max_threads} igir threads")
        store.update(lambda lib: setattr(lib, "igir_threads", body.value))
        return get_settings()

    # DATs ----------------------------------------------------------------------------

    @router.get("/dats")
    def list_dats(conn: Conn):
        library = store.load()
        return [
            {
                "platform": pid,
                "active": row_dict(registry.active_version(conn, library, pid)),
                "order": dat_order(conn, library, pid),
                "own_order": own_order(library, pid),
                "versions": [dict(v) for v in registry.versions(conn, pid)],
                "folders": [f.label for f in library.folders if f.platform == pid],
                "titledb": title_ids(pid),
                "downloads": [
                    {
                        "source": source_id,
                        "label": settings.dats.sources[source_id].label,
                        "identification_only": settings.dats.sources[source_id].identification_only,
                    }
                    for source_id in registry.downloads(pid)
                ],
                "pages": [
                    {
                        "source": source_id,
                        "label": settings.dats.sources[source_id].label,
                        "url": url,
                    }
                    for source_id, url in registry.pages(pid)
                ],
            }
            for pid in platforms
        ]

    def registry_call(action):
        try:
            return action()
        except RegistryError as exc:
            raise bad_request(str(exc)) from exc

    async def read_upload(upload: UploadFile) -> bytes:
        limit = settings.dats.max_upload_bytes
        data = await upload.read(limit + 1)
        if len(data) > limit:
            raise bad_request("the file is larger than dats.max_upload_bytes")
        return data

    @router.post("/dats/{platform}/download")
    def dat_download(platform: str, conn: Conn, source: str = "libretro"):
        version_id = registry_call(lambda: registry.download(conn, platform, source))
        return {"version_id": version_id}

    @router.get("/titledb/files")
    def titledb_files():
        """Every titledb region file ("US.en")."""
        return registry_call(registry.titledb_files)

    @router.post("/dats/{platform}/titledb")
    def titledb_download(platform: str, conn: Conn, file: str):
        """A titledb region file for a title-ID platform (Switch)."""
        version_id = registry_call(lambda: registry.download_titledb(conn, platform, file))
        return {"version_id": version_id}

    @router.post("/dats/{platform}/upload")
    async def dat_upload(platform: str, conn: Conn, file: Annotated[UploadFile, File()]):
        data = await read_upload(file)
        version_id = registry_call(
            lambda: registry.add_upload(conn, platform, data, file.filename or "upload.dat")
        )
        return {"version_id": version_id}

    @router.post("/dats/pack")
    async def dat_pack(conn: Conn, file: Annotated[UploadFile, File()]):
        data = await read_upload(file)
        results = registry_call(lambda: registry.add_pack(conn, data))
        return [r.__dict__ for r in results]

    @router.delete("/dats/sources/{source}")
    def dat_remove_source(source: str, conn: Conn):
        """Every DAT of one source, on every platform, is removed (files included)."""
        if conn.execute("SELECT 1 FROM scan WHERE status = 'running'").fetchone():
            raise HTTPException(
                status_code=HTTPStatus.CONFLICT,
                detail="a scan is running: remove DATs once it has finished",
            )
        removed, from_platforms = registry_call(lambda: registry.remove_source(conn, source))
        return {"versions": removed, "platforms": from_platforms}

    @router.put("/dats/{platform}/active")
    def dat_activate(platform: str, body: ActiveVersion, conn: Conn):
        registry_call(lambda: registry.activate(conn, platform, body.version_id))
        return {"ok": True}

    @router.put("/dats/{platform}/pin")
    def dat_pin(platform: str, body: Pinned, conn: Conn):
        source = body.source
        if not source:
            first = registry.active_version(conn, store.load(), platform)
            source = first["source"] if first is not None else ""
        registry_call(lambda: registry.set_pinned(platform, source, body.pinned))
        return {"ok": True}

    @router.put("/dats/{platform}/order")
    def dat_set_order(platform: str, body: DatOrder, conn: Conn):
        """The order the platform's sources and online lookups identify files in, for
        every set of the platform; the next scan uses it."""
        if platform not in platforms:
            raise not_found("no such platform")
        registry_call(lambda: registry.set_order(platform, body.order, body.off))
        return dat_order(conn, store.load(), platform)

    def served(source_id: str) -> list[dict]:
        """The enabled platforms a source has a DAT for, each with that DAT's name when the
        platform names it (a side set)."""
        source = settings.dats.sources[source_id]
        found = []
        for pid, profile in platforms.items():
            if source.side:
                side = profile.side_dats.get(source_id)
                if side is not None:
                    found.append({"platform": pid, "dat_name": side.dat_name})
            elif source_id in registry.downloads(pid) or (
                profile.dat_download and profile.dat_family == source_id
            ):
                found.append({"platform": pid, "dat_name": None})
        return found

    def any_platform(source_id: str) -> bool:
        """A source neither downloaded nor made by one family: any platform's DAT can be
        uploaded as it."""
        source = settings.dats.sources[source_id]
        fetched = source.url_template or source.index_url or source.page_template
        return not fetched and source_id not in settings.dats.families

    def dat_sources(library: Library) -> list[dict]:
        """Every source and online lookup, whether it is on for every platform, and the
        platforms it serves (`every`: any platform)."""
        off = set(library.dat_off)
        titledb_id = settings.titledb.short_label
        found = [
            {
                "id": entry,
                "label": entry_label(entry),
                "short_label": (
                    settings.dats.sources[entry].short_label
                    if entry in settings.dats.sources
                    else LOOKUP_LABELS[entry]
                ),
                "lookup": entry in LOOKUP_LABELS,
                "side": entry in settings.dats.sources and settings.dats.sources[entry].side,
                "on": entry in LOOKUP_LABELS or entry not in off,
                "every": entry in LOOKUP_LABELS or any_platform(entry),
                "platforms": [] if entry in LOOKUP_LABELS else served(entry),
            }
            for entry in settings.dats.priority
        ]
        found.append(
            {
                "id": titledb_id,
                "label": settings.titledb.label,
                "short_label": titledb_id,
                "lookup": False,
                "side": True,
                "on": titledb_id not in off,
                "every": False,
                "platforms": [
                    {"platform": pid, "dat_name": None} for pid in platforms if title_ids(pid)
                ],
            }
        )
        return found

    @router.get("/dat-sources")
    def get_dat_sources():
        """Every DAT source and online lookup, with the platforms it serves."""
        return dat_sources(store.load())

    @router.put("/dat-sources")
    def set_dat_sources(body: GlobalOff):
        """The sources switched off on every platform; the next scan of each set uses it."""
        registry_call(lambda: registry.set_global_off(body.off))
        return dat_sources(store.load())

    # Console keys (3DS decryption) ----------------------------------------------------
    # Only whether each file is there is ever returned: the keys never leave the server.

    @router.get("/keys")
    def keys():
        return decrypt.key_status(settings)

    @router.post("/keys/{kind}")
    async def add_key(kind: str, file: Annotated[UploadFile, File()]):
        data = await file.read(settings.decryption.max_upload_bytes + 1)
        try:
            decrypt.store_key(settings, kind, data)
        except decrypt.KeyFileError as exc:
            raise bad_request(str(exc)) from exc
        return decrypt.key_status(settings)

    @router.delete("/keys/{kind}")
    def remove_key(kind: str):
        try:
            decrypt.remove_key(settings, kind)
        except decrypt.KeyFileError as exc:
            raise not_found(str(exc)) from exc
        return decrypt.key_status(settings)

    @router.get("/folders/{label}/wiiu-keys.txt")
    def wiiu_keys_txt(label: str):
        """The disc keys in the set's keys folder, as Cemu's keys.txt (the user's own files,
        given back to them)."""
        folder = folder_or_404(label)
        if settings.platforms.profiles[folder.platform].disc_keys_dir is None:
            raise not_found(f"{label} keeps no disc keys")
        found = disc_keys.set_keys(settings, folder.platform, folder_root(folder))
        return PlainTextResponse(
            disc_keys.export_text(settings, found),
            headers={
                "Content-Disposition": (f'attachment; filename="{settings.wiiu_keys.export_file}"')
            },
        )

    @router.get("/wiiu/list.csv")
    def wiiu_list_csv(conn: Conn):
        """The Wii U list as CSV, one row per disc the app converted, each named from the
        Redump DAT of the platform (left empty without that DAT or a game in it)."""
        library = store.load()
        indexes = [
            scanner.disc_index(registry.load(e.version))
            for platform, profile in platforms.items()
            if makes_wua(profile)
            for e in registry.entries(conn, library, platform)
            if e.id == profile.dat_family and e.version is not None
        ]
        rows: list[tuple[tuple, tuple]] = []
        for disc_size, crc32, md5, sha1, folder_sha1, wua_size, wua_sha1 in conn.execute(
            "SELECT disc_size, disc_crc32, disc_md5, disc_sha1, folder_sha1, wua_size, "
            "wua_sha1 FROM wiiu_list"
        ):
            names: set[str] = set()
            for index in indexes:
                names |= index.get((sha1, disc_size), set()) | index.get((crc32, disc_size), set())
            name = settings.wiiu_keys.list_export_names_join.join(sorted(names))
            # Named discs first, by name; then the rest; equal names by the disc's SHA-1.
            order = (not name, name, sha1)
            row = (name, disc_size, crc32, md5, sha1, folder_sha1, wua_size, wua_sha1)
            rows.append((order, row))
        text = io.StringIO()
        writer = csv.writer(text, lineterminator="\n")
        writer.writerow(WIIU_LIST_COLUMNS)
        writer.writerows(row for _, row in sorted(rows))
        return PlainTextResponse(
            text.getvalue(),
            media_type="text/csv",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{settings.wiiu_keys.list_export_file}"'
                )
            },
        )

    return router
