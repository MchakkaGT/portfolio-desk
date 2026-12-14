"""Export, verify, and restore the allowlisted Portfolio Desk state."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .data_paths import DATA_DIR, PRIVATE_DIR


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PRIVATE = PRIVATE_DIR
TABLES = {
    "portfolio-history.sqlite3": ("portfolio_snapshots",),
    "research.sqlite3": ("research",),
    "decision_journal.sqlite3": ("decisions", "reviews"),
    "paper.sqlite3": ("settings", "predictions", "events"),
    "paper-decisions.sqlite3": ("decisions", "horizons", "assessments"),
    "intraday.sqlite3": ("intraday_bars", "intraday_coverage"),
    "monitor_state.sqlite3": ("notifications",),
}
CACHES = {"dashboard_trades.json", "dashboard_cash.json"}
ALLOWED = TABLES.keys() | CACHES
MANIFEST = "manifest.json"
FORMAT = "portfolio-desk-private-v1"
MAX_BYTES = 512 * 1024 * 1024
MAX_MANIFEST = 64 * 1024


def _state_paths(directory: Path | None) -> dict[str, Path]:
    if directory is not None:
        directory = directory.expanduser().absolute()
        return {name: directory / name for name in ALLOWED}
    return {name: (DATA_DIR if name in TABLES else DEFAULT_PRIVATE) / name for name in ALLOWED}


def _file(path: Path) -> bool:
    """Check an optional regular file, refusing links and special files."""
    if path.is_symlink():
        raise ValueError(f"Refusing a linked state file: {path.name}.")
    if not path.exists():
        return False
    if not path.is_file():
        raise ValueError(f"Expected a regular state file: {path.name}.")
    return True


def _directory(path: Path, *, optional: bool) -> bool:
    if path.is_symlink():
        raise ValueError("Use a real directory for private data, not a symbolic link.")
    if optional and not path.exists():
        return False
    if not path.is_dir():
        raise ValueError("Private data directory is missing or is not a directory.")
    return True


def _archive_path(path: Path) -> Path:
    path = path.expanduser().absolute()
    if path.is_symlink() or path.resolve().is_relative_to(ROOT):
        raise ValueError("Keep the private archive outside the repository and use a non-linked path.")
    return path


def _protected_open(path: Path):
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    return os.fdopen(descriptor, "wb")


def _connect(path: Path):
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA trusted_schema = OFF")
    return connection


def _sqlite_counts(path: Path) -> dict[str, int]:
    with closing(_connect(path)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError(f"SQLite integrity check failed: {path.name}.")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError(f"SQLite relationship check failed: {path.name}.")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        expected = TABLES[path.name]
        if not set(expected).issubset(tables):
            raise ValueError(f"Expected Portfolio Desk tables are missing: {path.name}.")
        return {table: db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                for table in expected}


def _describe(path: Path) -> dict:
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise ValueError(f"State file exceeds the archive size limit: {path.name}.")
    with path.open("rb") as handle:
        checksum = hashlib.file_digest(handle, "sha256").hexdigest()
    result = {"bytes": size, "sha256": checksum}
    if path.name in TABLES:
        result["rows"] = _sqlite_counts(path)
    else:
        with path.open(encoding="utf-8") as handle:
            cache = json.load(handle)
        if cache is not None and not isinstance(cache, dict):
            raise ValueError(f"Unexpected dashboard cache format: {path.name}.")
    return result


def _backup(source: Path, destination: Path):
    with _protected_open(destination):
        pass
    if source.name in TABLES:
        with closing(_connect(source)) as existing, closing(sqlite3.connect(destination)) as copy:
            existing.backup(copy)
            # Keep the archived database self-contained rather than relying on WAL files.
            copy.execute("PRAGMA journal_mode=DELETE")
    else:
        shutil.copyfile(source, destination)


def export_archive(archive: Path, source_dir: Path | None = None) -> dict:
    archive = _archive_path(archive)
    paths = _state_paths(source_dir)
    for directory in {path.parent for path in paths.values()}:
        _directory(directory, optional=False)
    with TemporaryDirectory(prefix="portfolio-desk-export-") as tmp:
        stage = Path(tmp)
        manifest = {"format": FORMAT, "exported_at": datetime.now(timezone.utc).isoformat(), "files": {}}
        for name, source in sorted(paths.items()):
            if not _file(source):
                continue
            if source.stat().st_size > MAX_BYTES:
                raise ValueError(f"State file exceeds the archive size limit: {name}.")
            destination = stage / name
            _backup(source, destination)
            manifest["files"][name] = _describe(destination)
        if not manifest["files"]:
            raise ValueError("No recognized Portfolio Desk data was found.")
        if sum(item["bytes"] for item in manifest["files"].values()) > MAX_BYTES:
            raise ValueError("Combined state exceeds the archive size limit.")
        handle = _protected_open(archive)
        try:
            with handle, zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED) as output:
                output.writestr(MANIFEST, json.dumps(manifest, indent=2))
                for name in manifest["files"]:
                    output.write(stage / name, arcname=name)
        except BaseException:
            archive.unlink(missing_ok=True)
            raise
    return manifest


def _manifest(archive: zipfile.ZipFile) -> dict:
    infos = archive.infolist()
    names = [member.filename for member in infos]
    if (len(names) != len(set(names)) or MANIFEST not in names or
            set(names) - (ALLOWED | {MANIFEST})):
        raise ValueError("The archive contains an invalid, duplicate, or unexpected entry.")
    if any(info.is_dir() or stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1
           for info in infos):
        raise ValueError("Archive members must be ordinary unencrypted files. Decrypt the outer archive first.")
    if archive.getinfo(MANIFEST).file_size > MAX_MANIFEST or sum(
            info.file_size for info in infos if info.filename != MANIFEST) > MAX_BYTES:
        raise ValueError("Archive exceeds the allowed unpacked size.")
    manifest = json.loads(archive.read(MANIFEST))
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise ValueError("Unrecognized Portfolio Desk archive version.")
    entries = manifest.get("files")
    if not isinstance(entries, dict) or not entries or set(names) != set(entries) | {MANIFEST}:
        raise ValueError("Archive members do not match the manifest.")
    for name, entry in entries.items():
        if (not isinstance(entry, dict) or type(entry.get("bytes")) is not int
                or entry["bytes"] != archive.getinfo(name).file_size
                or not isinstance(entry.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])):
            raise ValueError(f"Invalid manifest entry: {name}.")
    return manifest


def _stage_archive(archive: Path, stage: Path) -> dict:
    with zipfile.ZipFile(_archive_path(archive), "r") as source:
        manifest = _manifest(source)
        for name, expected in manifest["files"].items():
            item = stage / name
            # Use exact allowlisted names rather than ZipFile.extract().
            with source.open(name) as packed, _protected_open(item) as unpacked:
                shutil.copyfileobj(packed, unpacked)
            if _describe(item) != expected:
                raise ValueError(f"Integrity or row count mismatch: {name}.")
    return manifest


def verify_archive(archive: Path) -> dict:
    with TemporaryDirectory(prefix="portfolio-desk-verify-") as tmp:
        return _stage_archive(archive, Path(tmp))


def _existing(paths: dict[str, Path], files: dict) -> set[str]:
    found = set()
    for name, expected in files.items():
        destination = paths[name]
        if name in TABLES and any(
                destination.with_name(f"{name}{suffix}").exists()
                or destination.with_name(f"{name}{suffix}").is_symlink()
                for suffix in ("-wal", "-shm", "-journal")):
            raise ValueError(f"Close the application before restoring: SQLite sidecar present for {name}.")
        if _file(destination):
            if _describe(destination) != expected:
                raise ValueError(f"Existing state differs: {name}. Nothing was overwritten. Use a fresh directory.")
            found.add(name)
    return found


def _install(source: Path, destination: Path) -> None:
    # A sibling inherits the destination ACL on Windows. Linking within the
    # destination directory publishes the verified file without overwriting.
    with NamedTemporaryFile(prefix=".restore-", dir=destination.parent, delete=False) as output:
        pending = Path(output.name)
        try:
            with source.open("rb") as existing:
                shutil.copyfileobj(existing, output)
            output.close()
            os.link(pending, destination)
        finally:
            output.close()
            pending.unlink(missing_ok=True)


def restore_archive(archive: Path, target_dir: Path | None = None) -> dict:
    paths = _state_paths(target_dir)
    directories = {path.parent for path in paths.values()}
    _archive_path(archive)
    # Validate before publishing any state. A same-volume hard link gives an
    # atomic no-overwrite install on local NTFS and macOS filesystems.
    for directory in directories:
        _directory(directory, optional=True)
    for directory in directories:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".restore-", dir=paths["paper.sqlite3"].parent) as tmp:
        stage = Path(tmp)
        manifest = _stage_archive(archive, stage)
        present = _existing(paths, manifest["files"])
        installed = []
        try:
            for name in manifest["files"]:
                if name not in present:
                    _install(stage / name, paths[name])
                    installed.append(name)
            if _existing(paths, manifest["files"]) != set(manifest["files"]):
                raise ValueError("Restored data does not match the archive.")
        except BaseException:
            for name in installed:
                paths[name].unlink(missing_ok=True)
            raise
    return {"installed": sorted(installed), "already_present": sorted(present), "manifest": manifest}


def verify_restored(archive: Path, target_dir: Path | None = None) -> dict:
    manifest = verify_archive(archive)
    paths = _state_paths(target_dir)
    for directory in {path.parent for path in paths.values()}:
        _directory(directory, optional=True)
    found = _existing(paths, manifest["files"])
    missing = set(manifest["files"]) - found
    if missing:
        raise ValueError("Restored files are missing: " + ", ".join(sorted(missing)) + ".")
    return {"verified": sorted(found), "manifest": manifest}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("export", "verify", "restore", "verify-restored"):
        sub = commands.add_parser(command)
        sub.add_argument("archive", type=Path, help="Decrypted ZIP outside the Git checkout.")
        if command == "export":
            sub.add_argument("--source-dir", type=Path, help="Read all files from one explicit directory.")
        elif command in ("restore", "verify-restored"):
            sub.add_argument("--target-dir", type=Path, help="Use one explicit directory for all files.")
    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            result = export_archive(args.archive, args.source_dir)
        elif args.command == "verify":
            result = verify_archive(args.archive)
        elif args.command == "restore":
            result = restore_archive(args.archive, args.target_dir)
        else:
            result = verify_restored(args.archive, args.target_dir)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, zipfile.BadZipFile) as exc:
        print(f"Private migration: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
