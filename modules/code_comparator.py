import difflib
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath

from config import (
    CODE_DIFF_EXCLUDED_DIRECTORIES,
    CODE_DIFFS_DIR,
    JAVASCRIPT_EXTENSIONS,
)

logger = logging.getLogger(__name__)

_HUNK_HEADER = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:.*)$"
)


class CodeComparisonError(Exception):
    """Raised when formatted JavaScript files cannot be compared safely."""


class CodeChangeKind(str, Enum):
    FORMATTING_ONLY = "formatting_only"
    CODE_CHANGED = "code_changed"


@dataclass(frozen=True)
class CodeFileComparison:
    relative_path: str
    kind: CodeChangeKind
    added_lines: int = 0
    removed_lines: int = 0
    diff_path: Path | None = None


@dataclass(frozen=True)
class CodeComparisonResult:
    files: tuple[CodeFileComparison, ...]


class DiffRowChangeType(str, Enum):
    UNCHANGED = "unchanged"
    DELETED = "deleted"
    ADDED = "added"
    MODIFIED = "modified"


@dataclass(frozen=True)
class SideBySideDiffRow:
    previous_line_number: int | None
    previous_code: str
    latest_line_number: int | None
    latest_code: str
    change_type: DiffRowChangeType


class UnifiedDiffParseError(Exception):
    """Raised when a unified diff cannot be parsed into comparison rows."""


def parse_unified_diff(diff_path: Path) -> tuple[SideBySideDiffRow, ...]:
    """Read an existing unified diff file and return line-numbered side-by-side rows."""
    try:
        diff_text = diff_path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise UnifiedDiffParseError(f"Could not read unified diff {diff_path}: {error}") from error
    return parse_unified_diff_text(diff_text)


def parse_unified_diff_text(diff_text: str) -> tuple[SideBySideDiffRow, ...]:
    """Parse unified hunks, pairing replacements only within a contiguous change block."""
    rows: list[SideBySideDiffRow] = []
    deleted_lines: list[tuple[int, str]] = []
    added_lines: list[tuple[int, str]] = []
    previous_line_number: int | None = None
    latest_line_number: int | None = None
    in_hunk = False

    def flush_change_block() -> None:
        pair_count = max(len(deleted_lines), len(added_lines))
        for index in range(pair_count):
            previous_line = deleted_lines[index] if index < len(deleted_lines) else None
            latest_line = added_lines[index] if index < len(added_lines) else None
            if previous_line is not None and latest_line is not None:
                change_type = DiffRowChangeType.MODIFIED
            elif previous_line is not None:
                change_type = DiffRowChangeType.DELETED
            else:
                change_type = DiffRowChangeType.ADDED
            rows.append(
                SideBySideDiffRow(
                    previous_line_number=previous_line[0] if previous_line else None,
                    previous_code=previous_line[1] if previous_line else "",
                    latest_line_number=latest_line[0] if latest_line else None,
                    latest_code=latest_line[1] if latest_line else "",
                    change_type=change_type,
                )
            )
        deleted_lines.clear()
        added_lines.clear()

    for line in diff_text.splitlines():
        if line.startswith("@@"):
            flush_change_block()
            match = _HUNK_HEADER.match(line)
            if match is None:
                raise UnifiedDiffParseError(f"Invalid unified diff hunk header: {line}")
            previous_line_number = int(match.group(1))
            latest_line_number = int(match.group(3))
            in_hunk = True
            continue

        if not in_hunk or line.startswith("\\"):
            continue

        if line.startswith(" "):
            flush_change_block()
            rows.append(
                SideBySideDiffRow(
                    previous_line_number,
                    line[1:],
                    latest_line_number,
                    line[1:],
                    DiffRowChangeType.UNCHANGED,
                )
            )
            previous_line_number += 1
            latest_line_number += 1
        elif line.startswith("-"):
            deleted_lines.append((previous_line_number, line[1:]))
            previous_line_number += 1
        elif line.startswith("+"):
            added_lines.append((latest_line_number, line[1:]))
            latest_line_number += 1
        else:
            raise UnifiedDiffParseError(
                f"Unexpected line inside unified diff hunk: {line}"
            )

    flush_change_block()
    return tuple(rows)


def compare_formatted_javascript(
    previous_directory: Path,
    latest_directory: Path,
    previous_version: str,
    latest_version: str,
    output_directory: Path = CODE_DIFFS_DIR,
) -> CodeComparisonResult:
    """Compare matching formatted files and save diffs for content changes only."""
    for label, directory in (
        ("previous", previous_directory),
        ("latest", latest_directory),
    ):
        if not directory.is_dir():
            raise CodeComparisonError(
                f"The {label} formatted directory does not exist: {directory}"
            )

    previous_files = _list_javascript_files(previous_directory)
    latest_files = _list_javascript_files(latest_directory)
    if previous_files.keys() != latest_files.keys():
        previous_only = sorted(previous_files.keys() - latest_files.keys())
        latest_only = sorted(latest_files.keys() - previous_files.keys())
        raise CodeComparisonError(
            "Formatted file sets do not match. "
            f"Missing from latest: {previous_only[:5]}; "
            f"missing from previous: {latest_only[:5]}"
        )

    pending_diffs: list[tuple[str, str, int, int]] = []
    results: list[CodeFileComparison] = []

    try:
        for relative_path in sorted(previous_files):
            previous_text = previous_files[relative_path].read_text(
                encoding="utf-8", errors="replace"
            )
            latest_text = latest_files[relative_path].read_text(
                encoding="utf-8", errors="replace"
            )

            if previous_text == latest_text:
                results.append(
                    CodeFileComparison(
                        relative_path, CodeChangeKind.FORMATTING_ONLY
                    )
                )
                continue

            diff_lines = list(
                difflib.unified_diff(
                    previous_text.splitlines(keepends=True),
                    latest_text.splitlines(keepends=True),
                    fromfile=f"{previous_version}/{relative_path}",
                    tofile=f"{latest_version}/{relative_path}",
                )
            )
            added_lines = sum(
                line.startswith("+") and not line.startswith("+++")
                for line in diff_lines
            )
            removed_lines = sum(
                line.startswith("-") and not line.startswith("---")
                for line in diff_lines
            )
            pending_diffs.append(
                (relative_path, "".join(diff_lines), added_lines, removed_lines)
            )
    except OSError as error:
        raise CodeComparisonError(f"Could not read formatted JavaScript: {error}") from error

    diff_root = output_directory / f"{previous_version}_to_{latest_version}"
    try:
        output_directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=f".{diff_root.name}-", dir=output_directory
        ) as staging_name:
            staging_directory = Path(staging_name)
            staged_diff_root = staging_directory / "new"
            staged_diff_root.mkdir()
            for relative_path, diff_text, added_lines, removed_lines in pending_diffs:
                diff_file = staged_diff_root / PurePosixPath(f"{relative_path}.diff")
                diff_file.parent.mkdir(parents=True, exist_ok=True)
                diff_file.write_text(diff_text, encoding="utf-8", newline="")

            backup = None
            if diff_root.exists() or diff_root.is_symlink():
                backup = staging_directory / "previous"
                os.replace(diff_root, backup)
            try:
                os.replace(staged_diff_root, diff_root)
            except OSError:
                if backup is not None:
                    os.replace(backup, diff_root)
                raise
    except OSError as error:
        raise CodeComparisonError(f"Could not replace code diffs: {error}") from error

    for relative_path, _, added_lines, removed_lines in pending_diffs:
        results.append(
            CodeFileComparison(
                relative_path,
                CodeChangeKind.CODE_CHANGED,
                added_lines,
                removed_lines,
                diff_root / PurePosixPath(f"{relative_path}.diff"),
            )
        )

    results.sort(key=lambda result: result.relative_path)
    final_result = CodeComparisonResult(tuple(results))
    logger.debug(
        "Compared %d formatted JavaScript files: %d code changes, %d formatting-only",
        len(final_result.files),
        sum(item.kind is CodeChangeKind.CODE_CHANGED for item in final_result.files),
        sum(item.kind is CodeChangeKind.FORMATTING_ONLY for item in final_result.files),
    )
    return final_result


def _list_javascript_files(root: Path) -> dict[str, Path]:
    return {
        path.relative_to(root).as_posix(): path
        for path in root.rglob("*")
        if path.is_file()
        and not path.is_symlink()
        and PurePosixPath(path.name).suffix.lower() in JAVASCRIPT_EXTENSIONS
        and not _is_excluded_from_code_diff(path.relative_to(root).as_posix())
    }


def _is_excluded_from_code_diff(relative_path: str) -> bool:
    path_parts = PurePosixPath(relative_path).parts
    for excluded_directory in CODE_DIFF_EXCLUDED_DIRECTORIES:
        excluded_parts = PurePosixPath(
            excluded_directory.replace("\\", "/")
        ).parts
        if len(excluded_parts) == 1 and excluded_parts[0] in path_parts:
            return True
        if len(excluded_parts) > 1 and path_parts[: len(excluded_parts)] == excluded_parts:
            return True
    return False
