"""Recursive input-folder scanner with duplicate-content detection."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from config.settings import IGNORED_DIRECTORIES, IGNORED_NAMES, IGNORED_PATTERNS, SUPPORTED_EXTENSIONS
from processing.logging_setup import get_logger
from processing.utils import file_sha256


@dataclass
class ScannedFile:
    path: Path
    relative_path: str
    extension: str
    size: int
    modified_at: datetime
    sha256: str
    duplicate_of: str | None = None
    extra_paths: list[Path] = field(default_factory=list)

    @property
    def is_duplicate(self) -> bool:
        return self.duplicate_of is not None


def _is_ignored_file(path: Path) -> bool:
    name = path.name
    lower = name.lower()
    if lower in IGNORED_NAMES:
        return True
    for pattern in IGNORED_PATTERNS:
        if pattern in lower:
            return True
    return False


def _is_ignored_dir(path: Path) -> bool:
    return path.name.lower() in IGNORED_DIRECTORIES


class FileScanner:
    def __init__(self, input_dir: Path, extra_paths: list[Path] | None = None) -> None:
        self.input_dir = input_dir
        self.extra_paths = extra_paths or []
        self.logger = get_logger()

    def scan(self) -> list[ScannedFile]:
        files: list[ScannedFile] = []
        files.extend(self._scan_directory(self.input_dir))
        for extra in self.extra_paths:
            if extra.is_file():
                scanned = self._make_scanned_file(extra)
                if scanned:
                    files.append(scanned)
        return self._deduplicate(files)

    def _scan_directory(self, directory: Path) -> list[ScannedFile]:
        if not directory.exists():
            self.logger.warning("Input directory does not exist: %s", directory)
            return []

        results: list[ScannedFile] = []
        for path in sorted(directory.rglob("*")):
            if path.is_dir():
                if _is_ignored_dir(path):
                    continue
                continue
            if _is_ignored_file(path):
                self.logger.debug("Ignoring temporary/irrelevant file: %s", path)
                continue
            if any(_is_ignored_dir(parent) for parent in path.parents):
                continue
            scanned = self._make_scanned_file(path)
            if scanned:
                results.append(scanned)
        return results

    def _make_scanned_file(self, path: Path) -> ScannedFile | None:
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            self.logger.debug("Ignoring unsupported extension: %s", path)
            return None
        try:
            stat = path.stat()
            digest = file_sha256(path)
        except OSError as exc:
            self.logger.error("Unable to read file %s: %s", path, exc)
            return None

        relative = self._relative(path)
        return ScannedFile(
            path=path,
            relative_path=relative,
            extension=path.suffix.lower(),
            size=stat.st_size,
            modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
            sha256=digest,
        )

    def _relative(self, path: Path) -> str:
        try:
            return str(path.resolve().relative_to(self.input_dir.resolve()))
        except ValueError:
            return str(path.resolve())

    @staticmethod
    def _deduplicate(files: list[ScannedFile]) -> list[ScannedFile]:
        seen: dict[str, str] = {}
        for item in files:
            if item.sha256 in seen:
                item.duplicate_of = seen[item.sha256]
            else:
                seen[item.sha256] = item.relative_path
        return files
