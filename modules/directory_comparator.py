import filecmp
import json
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from config import (
    COMPARISON_REPORTS_DIR,
    EXTRACTED_DIR,
    is_excluded_directory_path,
)

logger = logging.getLogger(__name__)


class DirectoryComparisonError(Exception):
    """Raised when filesystem directories cannot be compared."""


@dataclass(frozen=True)
class DirectoryChanges:
    added: tuple[str, ...]
    deleted: tuple[str, ...]
    modified: tuple[str, ...]
    unchanged: tuple[str, ...] = ()


@dataclass(frozen=True)
class ComparisonResult:
    by_directory: dict[str, DirectoryChanges]


def compare_directories(
    previous_directory: Path, latest_directory: Path
) -> ComparisonResult:
    """Compare every file in two extracted filesystems."""
    for label, directory in (
        ("previous", previous_directory),
        ("latest", latest_directory),
    ):
        if not directory.is_dir():
            raise DirectoryComparisonError(
                f"The {label} filesystem directory does not exist: {directory}"
            )

    try:
        previous_files = _list_files(previous_directory)
        latest_files = _list_files(latest_directory)
        changes: dict[str, dict[str, list[str]]] = {}

        for relative_path in sorted(previous_files.keys() | latest_files.keys()):
            previous_path = previous_files.get(relative_path)
            latest_path = latest_files.get(relative_path)

            if previous_path is None:
                _record_change(changes, relative_path, "added")
            elif latest_path is None:
                _record_change(changes, relative_path, "deleted")
            elif not _files_match(previous_path, latest_path):
                _record_change(changes, relative_path, "modified")
            else:
                _record_change(changes, relative_path, "unchanged")

        result = ComparisonResult(
            by_directory={
                directory: DirectoryChanges(
                    added=tuple(sorted(directory_changes["added"])),
                    deleted=tuple(sorted(directory_changes["deleted"])),
                    modified=tuple(sorted(directory_changes["modified"])),
                    unchanged=tuple(sorted(directory_changes["unchanged"])),
                )
                for directory, directory_changes in sorted(changes.items())
            }
        )
    except OSError as error:
        raise DirectoryComparisonError(f"Could not compare filesystems: {error}") from error

    logger.debug(
        "Filesystem comparison found %d added, %d deleted, %d modified and %d "
        "unchanged files across %d directories",
        sum(len(group.added) for group in result.by_directory.values()),
        sum(len(group.deleted) for group in result.by_directory.values()),
        sum(len(group.modified) for group in result.by_directory.values()),
        sum(len(group.unchanged) for group in result.by_directory.values()),
        len(result.by_directory),
    )
    return result


def write_comparison_report(
    result: ComparisonResult,
    previous_version: str,
    latest_version: str,
    output_directory: Path = COMPARISON_REPORTS_DIR,
) -> Path:
    """Atomically replace the per-file JSON report for this version pair."""
    report_path = output_directory / f"{previous_version}_to_{latest_version}.json"

    payload = {
        "previous_version": previous_version,
        "latest_version": latest_version,
        "directories": {
            directory: {
                "added": list(changes.added),
                "deleted": list(changes.deleted),
                "modified": list(changes.modified),
                "unchanged": list(changes.unchanged),
            }
            for directory, changes in result.by_directory.items()
        },
    }

    temporary_report = None
    try:
        output_directory.mkdir(parents=True, exist_ok=True)
        file_descriptor, temporary_path = tempfile.mkstemp(
            prefix=f".{report_path.name}.",
            suffix=".tmp",
            dir=output_directory,
        )
        os.close(file_descriptor)
        temporary_report = Path(temporary_path)
        with temporary_report.open("w", encoding="utf-8") as report_file:
            json.dump(payload, report_file, indent=2)
            report_file.write("\n")
        os.replace(temporary_report, report_path)
    except OSError as error:
        if temporary_report is not None:
            temporary_report.unlink(missing_ok=True)
        raise DirectoryComparisonError(
            f"Could not write comparison report {report_path}: {error}"
        ) from error

    return report_path


def _list_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for path in root.rglob("*"):
        if not (path.is_symlink() or path.is_file()):
            continue

        relative_path = path.relative_to(root).as_posix()
        if is_excluded_directory_path(relative_path):
            continue
        files[relative_path] = path
    return files


def _files_match(previous_path: Path, latest_path: Path) -> bool:
    previous_is_symlink = previous_path.is_symlink()
    latest_is_symlink = latest_path.is_symlink()

    if previous_is_symlink or latest_is_symlink:
        return (
            previous_is_symlink
            and latest_is_symlink
            and previous_path.readlink() == latest_path.readlink()
        )

    return filecmp.cmp(previous_path, latest_path, shallow=False)


def _record_change(
    changes: dict[str, dict[str, list[str]]], relative_path: str, change_type: str
) -> None:
    parent_directory = relative_path.rpartition("/")[0] or "."
    directory_changes = changes.setdefault(
        parent_directory,
        {"added": [], "deleted": [], "modified": [], "unchanged": []},
    )
    directory_changes[change_type].append(relative_path)


def get_version_directory(version: object, extracted_directory: Path = EXTRACTED_DIR) -> Path:
    """Return the extracted directory corresponding to a release version."""
    return extracted_directory / f"version_{version}"