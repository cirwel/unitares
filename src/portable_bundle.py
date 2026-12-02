"""Wheel-safe codec for the neutral, offline ``unitares.shared-memory.bundle`` v1 format.

Kept free of database, cache, and server runtime imports so standalone entrypoints
(including ``unitares-trial`` and ``scripts/dev/portable_knowledge_bundle.py``) can
export, validate, and import findings with Python's standard library alone.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any, Iterable


BUNDLE_SCHEMA = "unitares.shared-memory.bundle"
BUNDLE_VERSION = 1
RECORDS_FILENAME = "discoveries.jsonl"
MANIFEST_FILENAME = "manifest.json"
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
_REQUIRED_FIELDS = frozenset({"id", "agent_id", "type", "summary"})


class BundleValidationError(ValueError):
    """Raised when a portability bundle cannot be trusted."""


def canonical_json(value: Any) -> str:
    """Serialize a JSON object deterministically for hashing and idempotent compare."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_records(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    checked: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise BundleValidationError(f"record {index} must be an object")
        missing = sorted(_REQUIRED_FIELDS.difference(record))
        if missing:
            raise BundleValidationError(
                f"record {index} is missing required fields: {', '.join(missing)}"
            )
        discovery_id = str(record["id"]).strip()
        if not discovery_id:
            raise BundleValidationError(f"record {index} has an empty id")
        if discovery_id in seen:
            raise BundleValidationError(f"duplicate discovery id: {discovery_id}")
        seen.add(discovery_id)
        checked.append(dict(record))
    return sorted(checked, key=lambda item: str(item["id"]))


def _write_private(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise BundleValidationError(f"refusing to overwrite symlink: {path.name}")
    temporary = path.with_name(f".{path.name}.tmp")
    if temporary.is_symlink():
        raise BundleValidationError(f"refusing to overwrite symlink: {temporary.name}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        temporary.replace(path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _read_regular_nofollow(path: Path, max_bytes: int, label: str) -> bytes:
    if path.is_symlink():
        raise BundleValidationError(f"refusing symlinked {label}: {path.name}")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise BundleValidationError(f"cannot read {label}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise BundleValidationError(f"{label} is not a regular file")
        if info.st_size > max_bytes:
            raise BundleValidationError(f"{label} exceeds size limit ({max_bytes} bytes)")
    except Exception:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise BundleValidationError(f"{label} exceeds size limit ({max_bytes} bytes)")
    return data


def create_bundle(
    records: Iterable[dict[str, Any]],
    output_dir: str | Path,
    *,
    created_at: str | None = None,
    source: str = "offline-json",
) -> dict[str, Any]:
    """Write canonical JSONL plus a content manifest and return the manifest."""
    checked = _validate_records(records)
    directory = Path(output_dir)
    if directory.is_symlink():
        raise BundleValidationError(f"refusing symlinked bundle directory: {directory}")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)

    body = "".join(f"{canonical_json(record)}\n" for record in checked).encode("utf-8")
    if len(body) > MAX_BUNDLE_BYTES:
        raise BundleValidationError(f"bundle records exceed size limit ({MAX_BUNDLE_BYTES} bytes)")
    records_path = directory / RECORDS_FILENAME
    _write_private(records_path, body)

    manifest = {
        "schema": BUNDLE_SCHEMA,
        "schema_version": BUNDLE_VERSION,
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
        "source": source,
        "files": {
            RECORDS_FILENAME: {
                "sha256": _sha256(body),
                "bytes": len(body),
                "records": len(checked),
            }
        },
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _write_private(directory / MANIFEST_FILENAME, manifest_bytes)
    return manifest


def validate_bundle(bundle_dir: str | Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Validate schema, hash, byte and record counts; return manifest + records."""
    directory = Path(bundle_dir)
    if directory.is_symlink():
        raise BundleValidationError(f"refusing symlinked bundle directory: {directory}")
    if not directory.is_dir():
        raise BundleValidationError(f"bundle directory not found: {directory}")

    try:
        manifest_raw = _read_regular_nofollow(
            directory / MANIFEST_FILENAME, MAX_MANIFEST_BYTES, MANIFEST_FILENAME
        )
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except BundleValidationError as exc:
        raise BundleValidationError(f"invalid manifest: {exc}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleValidationError(f"invalid manifest: {exc}") from exc

    if not isinstance(manifest, dict):
        raise BundleValidationError("invalid manifest: expected JSON object")
    if manifest.get("schema") != BUNDLE_SCHEMA:
        raise BundleValidationError("unknown bundle schema")
    if manifest.get("schema_version") != BUNDLE_VERSION:
        raise BundleValidationError(
            f"unsupported schema version: {manifest.get('schema_version')!r}"
        )
    files_obj = manifest.get("files")
    file_meta = files_obj.get(RECORDS_FILENAME) if isinstance(files_obj, dict) else None
    if not isinstance(file_meta, dict):
        raise BundleValidationError(f"manifest must describe {RECORDS_FILENAME}")

    declared_bytes = file_meta.get("bytes")
    if not isinstance(declared_bytes, int) or isinstance(declared_bytes, bool) or declared_bytes < 0:
        raise BundleValidationError("record byte count mismatch")
    if declared_bytes > MAX_BUNDLE_BYTES:
        raise BundleValidationError(f"{RECORDS_FILENAME} exceeds size limit ({MAX_BUNDLE_BYTES} bytes)")

    body = _read_regular_nofollow(directory / RECORDS_FILENAME, MAX_BUNDLE_BYTES, RECORDS_FILENAME)
    if len(body) != declared_bytes:
        raise BundleValidationError("record byte count mismatch")
    if _sha256(body) != file_meta.get("sha256"):
        raise BundleValidationError("record hash mismatch")

    records: list[dict[str, Any]] = []
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BundleValidationError(f"invalid UTF-8 in {RECORDS_FILENAME}: {exc}") from exc
    for line_number, line in enumerate(text.splitlines(), start=1):
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BundleValidationError(f"invalid JSON on record line {line_number}") from exc
        records.append(value)
    checked = _validate_records(records)
    if len(checked) != file_meta.get("records"):
        raise BundleValidationError("record count mismatch")
    return manifest, checked
