"""Restore a LiveGeo benchmark release ZIP into the native GeoWorld layout."""
from __future__ import annotations

import argparse
import base64
from collections import Counter, defaultdict
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tempfile
from zipfile import BadZipFile, ZipFile

from app.runtime.dynamic_events import normalize_event_payload
from world_module.registry import SCHEMA_VERSION

ROOT = Path(__file__).resolve().parents[1]
TABLES = ("environment.jsonl.gz", "evaluation.jsonl.gz", "tasks.jsonl")
INVALID_COMPONENT = re.compile(r'[\x00-\x1f\\:*?"<>|]')
WINDOWS_DEVICE = re.compile(r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)")


def relative_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or path.as_posix() != name or any(
        part == ".." or part.endswith((" ", ".")) or INVALID_COMPONENT.search(part)
        or WINDOWS_DEVICE.match(part)
        for part in path.parts
    ):
        raise ValueError(f"Unsafe archive path: {name!r}")
    return path


def native_path(path: Path) -> Path:
    if os.name == "nt":
        raw = str(path)
        return Path("\\\\?\\UNC\\" + raw[2:] if raw.startswith("\\\\") else "\\\\?\\" + raw)
    return path


def is_reparse_point(status: os.stat_result) -> bool:
    return stat.S_ISLNK(status.st_mode) or bool(
        getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def require_directory(path: Path) -> None:
    status = path.lstat()
    if is_reparse_point(status) or not stat.S_ISDIR(status.st_mode):
        raise ValueError(f"Import destination is not a regular directory: {path}")


@contextmanager
def import_lock(outputs: Path):
    outputs.mkdir(exist_ok=True)
    require_directory(outputs)
    path = outputs / ".livegeo-import.lock"
    if path.is_symlink() or (path.exists() and is_reparse_point(path.lstat())):
        raise ValueError(f"Unsafe import lock path: {path}")
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("Could not lock the import directory. Check for another LiveGeo import.") from exc
        yield


def file_digest(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.digest()


class ImportFiles:
    """Verify the entire destination set before publishing any payload files."""

    def __init__(self, root: Path, stage: Path):
        self.root = root
        self.stage = stage
        self.digests: dict[PurePosixPath, bytes] = {}
        self.pending: list[PurePosixPath] = []
        self._names: set[str] = set()
        self._checked_dirs = {root}

    def _check_parent(self, directory: Path) -> None:
        if directory in self._checked_dirs:
            return
        self._check_parent(directory.parent)
        try:
            require_directory(directory)
        except FileNotFoundError:
            pass
        self._checked_dirs.add(directory)

    def add(self, path: PurePosixPath, value: str | bytes) -> None:
        key = path.as_posix().casefold()
        if key in self._names:
            raise ValueError(f"Duplicate archive destination: {path}")
        self._names.add(key)
        contents = value.encode("utf-8") if isinstance(value, str) else value
        digest = hashlib.sha256(contents).digest()
        self.digests[path] = digest
        target = self.root / path
        self._check_parent(target.parent)
        try:
            status = target.lstat()
        except FileNotFoundError:
            staged = self.stage / path
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(contents)
            self.pending.append(path)
            return
        if is_reparse_point(status) or not stat.S_ISREG(status.st_mode):
            raise ValueError(f"Import destination is not a regular file: {path}")
        if status.st_size != len(contents) or file_digest(target) != digest:
            raise ValueError(f"Existing file differs: {path}")

    def json(self, path: PurePosixPath) -> dict:
        staged = self.stage / path
        source = staged if staged.is_file() else self.root / path
        return json.loads(source.read_text(encoding="utf-8"))

    def publish(self, manifest: PurePosixPath) -> None:
        published = []
        try:
            for path in sorted(self.pending, key=lambda path: path == manifest):
                target = self.root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                staged = self.stage / path
                if os.name == "nt":
                    # Windows rename fails if the destination has appeared.
                    staged.rename(target)
                else:
                    # POSIX rename can replace an existing file; link cannot.
                    os.link(staged, target)
                published.append(target)
        except BaseException:
            for created in reversed(published):
                created.unlink()
            raise


def json_rows(archive: ZipFile, name: str):
    with archive.open(name) as raw:
        stream = gzip.GzipFile(fileobj=raw) if name.endswith(".gz") else raw
        with io.TextIOWrapper(stream, encoding="utf-8") as text:
            for line_number, line in enumerate(text, 1):
                try:
                    yield json.loads(line)
                except ValueError as exc:
                    raise ValueError(f"Malformed JSON in {name}, line {line_number}") from exc


def archive_prefix(archive: ZipFile) -> str:
    names = [item.filename for item in archive.infolist() if not item.is_dir()]
    prefixes = [p for p in ("", "LiveGeo/") if all(p + name in names for name in TABLES)]
    if len(prefixes) != 1:
        raise ValueError("Expected the three LiveGeo data files together at the ZIP root or under LiveGeo/.")
    prefix = prefixes[0]
    tables = {prefix + name for name in TABLES}
    relevant = [n.casefold() for n in names if n in tables or n.startswith(prefix + "images/")]
    if len(relevant) != len(set(relevant)):
        raise ValueError("The ZIP has duplicate LiveGeo entries.")
    return prefix


def read_image(archive: ZipFile, prefix: str, value: str) -> bytes:
    member = prefix + "images/" + PurePosixPath(value.replace("\\", "/")).name if len(value) < 512 else ""
    if member in archive.NameToInfo:
        data = archive.read(member)
    else:
        data = base64.b64decode(value.split(",", 1)[-1], validate=True)
    if not data.startswith((b"\xff\xd8", b"\x89PNG\r\n\x1a\n")) and data[8:12] != b"WEBP":
        raise ValueError("An archived task image has an unsupported format.")
    return data


def restore_environment(archive: ZipFile, prefix: str, files: ImportFiles):
    records: dict[str, dict] = {}
    supplied_manifest = ""
    for row in json_rows(archive, prefix + "environment.jsonl.gz"):
        path = relative_path(row["path"])
        parts = path.parts
        if path.suffix != ".json" or len(parts) < 4 or parts[:2] not in {
            ("outputs", "worlds"), ("outputs", "benchmarks"), ("seeds", "calendars")
        }:
            raise ValueError(f"Unsupported environment destination: {path}")
        files.add(path, row["content"])
        if parts[:2] == ("outputs", "worlds") and len(parts) == 4 and path.name == "world_manifest.json":
            supplied_manifest = parts[2]
        if parts[:2] == ("outputs", "worlds") and len(parts) == 5 and parts[3] == "cities":
            city = json.loads(row["content"])
            if path.stem != city["city_id"] or city["city_id"] in records:
                raise ValueError(f"Invalid or duplicate city record: {path}")
            records[city["city_id"]] = city
    world_ids = {path.parts[2] for path in files.digests if path.parts[:2] == ("outputs", "worlds")}
    if len(world_ids) != 1 or not records:
        raise ValueError("The ZIP must contain one registered LiveGeo world and its city records.")
    world_id = world_ids.pop()
    cities = []
    for city_id, record in sorted(records.items()):
        version = int(record["active_version"])
        active = next((item for item in record["city_versions"] if item["version"] == version), None)
        if active is None:
            raise ValueError(f"City {city_id} has no record for active version {version}.")
        for snapshot in record["city_versions"]:
            asset = (snapshot.get("artifacts") or {}).get("map_world") or {}
            map_path = relative_path(asset["path"]) if asset.get("path") else None
            if snapshot is active and map_path not in files.digests:
                raise ValueError(f"The active map for {city_id} v{version} is missing from the ZIP.")
            if map_path not in files.digests:
                continue
            if map_path.parts[:3] != ("outputs", "worlds", world_id):
                raise ValueError(f"Map for {city_id} references a different world.")
            if files.digests[map_path] != bytes.fromhex(asset["sha256"]):
                raise ValueError(f"Frozen map for {city_id} v{snapshot['version']} has a different hash.")
        cities.append({
            "city_id": city_id, "city_name": record["city_name"], "active_version": version,
            "readiness": record.get("readiness"),
            "registry_path": f"outputs/worlds/{world_id}/cities/{city_id}.json",
        })
    manifest = PurePosixPath("outputs/worlds", world_id, "world_manifest.json")
    if supplied_manifest:
        actual = files.json(manifest)
        expected = {city["city_id"]: (city["active_version"], city["registry_path"]) for city in cities}
        supplied = actual["cities"]
        if (actual["world_id"] != world_id or len(supplied) != len(cities) or {
            item["city_id"]: (item["active_version"], item["registry_path"]) for item in supplied
        } != expected):
            raise ValueError("The bundled world manifest disagrees with its city registry.")
    else:
        content = {
            "schema_version": SCHEMA_VERSION, "world_id": world_id, "display_name": "LiveGeo",
            "lifecycle_status": "active", "import_mode": "livegeo_release",
            "city_count": len(cities), "city_ids": [city["city_id"] for city in cities],
            "cities": cities,
        }
        files.add(manifest, json.dumps(content, ensure_ascii=False, indent=2) + "\n")
    return world_id, records, manifest


def task_key(row: dict, user_prompt: str) -> tuple[str, str, str]:
    return str(row["task_id"]), row["task_type"], user_prompt


def restore_tasks(archive: ZipFile, prefix: str, files: ImportFiles, world: str, cities: dict):
    visible = Counter(task_key(row, row["user_prompt"]) for row in json_rows(archive, prefix + "tasks.jsonl"))
    paired = Counter()
    release_ids = set()
    task_dirs = set()
    dynamic = []
    unvalidated = images = 0
    for row in json_rows(archive, prefix + "evaluation.jsonl.gz"):
        folder = relative_path(row["task_dir"])
        parts = folder.parts
        if (len(parts) != 8 or parts[:2] != ("outputs", "benchmarks") or parts[3] != world
                or parts[4] not in cities or parts[6] != "tasks"):
            raise ValueError(f"Invalid benchmark task directory: {folder}")
        release_id = row["release_id"]
        if release_id in release_ids or folder in task_dirs:
            raise ValueError(f"Duplicate released task or task directory: {release_id} ({folder})")
        release_ids.add(release_id)
        task_dirs.add(folder)
        payload = row["files"]
        task = json.loads(payload["task.json"])
        if task["task_type"] != parts[2]:
            raise ValueError(f"Task type does not match its directory: {folder}")
        paired[task_key(row, task["user_prompt"])] += 1
        for name, value in payload.items():
            path = relative_path(name)
            if path.suffix != ".json":
                raise ValueError(f"Unexpected task file: {name}")
            files.add(folder / path, value)
        for name, value in row.get("image_files", {}).items():
            path = relative_path(name)
            if path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
                raise ValueError(f"Unexpected image file: {name}")
            files.add(folder / path, read_image(archive, prefix, value))
            images += 1
        asset = (task.get("summary") or {}).get("input_assets") or {}
        if asset.get("image_path") and folder / relative_path(asset["image_path"]) not in files.digests:
            raise ValueError(f"Declared task image is missing from the package: {folder}")
        unvalidated += "task_validation.json" not in payload
        if parts[2] == "dynamic_replanning":
            dynamic.append(folder)
    if not visible or paired != visible:
        raise ValueError("Public task records and evaluation records do not match.")
    return len(release_ids), images, unvalidated, dynamic


def event_warnings(files: ImportFiles, folders: list[PurePosixPath]) -> Counter:
    """Report missing packaged evidence without changing replay or formal admission."""
    ledgers = {}
    problems = Counter()
    for folder in folders:
        provenance = folder / "task_provenance.json"
        events = folder / "env_events.json"
        candidates = (folder.parent.parent / "city_event_ledger.json", folder.parents[2] / "city_event_ledger.json")
        ledger = next((path for path in candidates if path in files.digests), None)
        if ledger is None or provenance not in files.digests or events not in files.digests:
            problems["missing replay files"] += 1
            continue
        try:
            record = files.json(provenance)
            context = record.get("generation_context") or record
            city = record["city_id"]
            versions = context.get("world_city_versions") or context.get("required_city_versions") or {}
            version = int(str(versions.get(city, context.get("city_version"))).lstrip("vV"))
            binding = f"{record['world_id']}/{city}/v{version}"
            if ledger not in ledgers:
                bindings_by_event = defaultdict(set)
                for event in files.json(ledger)["events"]:
                    bindings_by_event[event["event_id"]].add(event.get("world_binding"))
                ledgers[ledger] = bindings_by_event
            own = normalize_event_payload(files.json(events))
            recorded = ledgers[ledger]
            if any(event["event_id"] not in recorded for event in own):
                problems["events absent from the frozen ledger"] += 1
            elif any(binding not in recorded[event["event_id"]] for event in own):
                problems["events with mismatched city-version bindings"] += 1
        except (KeyError, TypeError, ValueError):
            problems["invalid replay evidence"] += 1
    return problems


def import_livegeo(source: Path, root: Path = ROOT) -> None:
    root = native_path(root.resolve())
    outputs = root / "outputs"
    with ZipFile(source) as archive, import_lock(outputs):
        prefix = archive_prefix(archive)
        print("Checking the LiveGeo archive and destination files...", flush=True)
        with tempfile.TemporaryDirectory(prefix=".livegeo-import-", dir=outputs) as stage:
            files = ImportFiles(root, Path(stage))
            world, cities, manifest = restore_environment(archive, prefix, files)
            count, images, unvalidated, dynamic = restore_tasks(archive, prefix, files, world, cities)
            warnings = event_warnings(files, dynamic)
            if files.pending:
                print("Installing the verified files...", flush=True)
            files.publish(manifest)
            print(f"Imported {world}: {len(cities)} cities, {count} tasks, {images} images.")
            print(f"Wrote {len(files.pending)} files; reused {len(files.digests) - len(files.pending)} identical files.")
    if unvalidated:
        print(f"Warning: {unvalidated} task bundles lack task_validation.json for formal batch evaluation.")
    for reason, affected in sorted(warnings.items()):
        print(f"Warning: {affected} dynamic tasks have {reason}.")
    print(f"Start: python -m vis.server --world-id {world} --port 8769")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Path to the original LiveGeo.zip")
    args = parser.parse_args()
    try:
        import_livegeo(args.archive)
    except (BadZipFile, EOFError, OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"LiveGeo import failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
