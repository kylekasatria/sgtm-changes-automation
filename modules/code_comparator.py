from bisect import bisect_right
import difflib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath

from config import (
    CODE_COMPARISON_EXTENSIONS,
    CODE_DIFFS_DIR,
    JAVASCRIPT_EXTENSIONS,
    is_excluded_directory_path,
)

logger = logging.getLogger(__name__)

_HUNK_HEADER = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:.*)$"
)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class CodeComparisonError(Exception):
    """Raised when formatted code files cannot be compared safely."""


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
    """Compare matching formatted code files and save content-change diffs."""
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

    pending_diffs: list[
        tuple[str, str, int, int, tuple[int, ...], tuple[int, ...]]
    ] = []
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

            if PurePosixPath(relative_path).suffix.casefold() in JAVASCRIPT_EXTENSIONS:
                diff_text = "".join(
                    difflib.unified_diff(
                        previous_text.splitlines(keepends=True),
                        latest_text.splitlines(keepends=True),
                        fromfile=f"{previous_version}/{relative_path}",
                        tofile=f"{latest_version}/{relative_path}",
                    )
                )
                previous_moved: set[int] = set()
                latest_moved: set[int] = set()
            else:
                with tempfile.TemporaryDirectory(
                    prefix=".sgtm-git-diff-"
                ) as temp_name:
                    temp_directory = Path(temp_name)
                    previous_input = temp_directory / "previous"
                    latest_input = temp_directory / "latest"
                    previous_input.write_text(
                        previous_text, encoding="utf-8", newline=""
                    )
                    latest_input.write_text(latest_text, encoding="utf-8", newline="")

                    colored_diff = _run_git_diff(
                        previous_input,
                        latest_input,
                        detect_moved_lines=True,
                    )
                    previous_moved, latest_moved = _matching_moved_line_numbers(
                        colored_diff, previous_text, latest_text
                    )
                    git_diff = _run_git_diff(
                        previous_input,
                        latest_input,
                        detect_moved_lines=False,
                    )
                diff_text = _clean_unified_diff(
                    git_diff,
                    f"{previous_version}/{relative_path}",
                    f"{latest_version}/{relative_path}",
                )
            if not diff_text:
                continue
            diff_lines = diff_text.splitlines(keepends=True)
            added_lines = sum(
                line.startswith("+") and not line.startswith("+++")
                for line in diff_lines
            )
            removed_lines = sum(
                line.startswith("-") and not line.startswith("---")
                for line in diff_lines
            )
            pending_diffs.append(
                (
                    relative_path,
                    diff_text,
                    added_lines,
                    removed_lines,
                    tuple(sorted(previous_moved)),
                    tuple(sorted(latest_moved)),
                )
            )
    except OSError as error:
        raise CodeComparisonError(f"Could not read formatted code files: {error}") from error

    diff_root = output_directory / f"{previous_version}_to_{latest_version}"
    try:
        output_directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=f".{diff_root.name}-", dir=output_directory
        ) as staging_name:
            staging_directory = Path(staging_name)
            staged_diff_root = staging_directory / "new"
            staged_diff_root.mkdir()
            moved_line_metadata = {}
            for (
                relative_path,
                diff_text,
                added_lines,
                removed_lines,
                previous_moved,
                latest_moved,
            ) in pending_diffs:
                diff_file = staged_diff_root / PurePosixPath(f"{relative_path}.diff")
                diff_file.parent.mkdir(parents=True, exist_ok=True)
                diff_file.write_text(diff_text, encoding="utf-8", newline="")
                if previous_moved or latest_moved:
                    moved_line_metadata[relative_path] = {
                        "previous": previous_moved,
                        "latest": latest_moved,
                    }
            if moved_line_metadata:
                (staged_diff_root / ".moved_lines.json").write_text(
                    json.dumps(moved_line_metadata, indent=2) + "\n",
                    encoding="utf-8",
                )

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

    for (
        relative_path,
        _,
        added_lines,
        removed_lines,
        _previous_moved,
        _latest_moved,
    ) in pending_diffs:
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
        "Compared %d formatted code files: %d code changes, %d formatting-only",
        len(final_result.files),
        sum(item.kind is CodeChangeKind.CODE_CHANGED for item in final_result.files),
        sum(item.kind is CodeChangeKind.FORMATTING_ONLY for item in final_result.files),
    )
    return final_result


def _run_git_diff(
    previous_path: Path,
    latest_path: Path,
    *,
    detect_moved_lines: bool,
) -> str:
    git_executable = shutil.which("git")
    if git_executable is None:
        raise CodeComparisonError(
            "Git was not found on PATH. Install Git before comparing formatted code."
        )

    command = [git_executable]
    if detect_moved_lines:
        command.extend(
            [
                "-c",
                "color.diff.oldMoved=bold magenta",
                "-c",
                "color.diff.newMoved=bold cyan",
            ]
        )
    command.extend(
        [
            "diff",
            "--no-index",
            "--color=always" if detect_moved_lines else "--no-color",
            "--diff-algorithm=histogram",
            "--unified=0" if detect_moved_lines else "--unified=3",
        ]
    )
    if detect_moved_lines:
        command.extend(
            [
                "--color-moved=plain",
                "--color-moved-ws=allow-indentation-change",
            ]
        )
    command.extend(["--", str(previous_path), str(latest_path)])

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            text=True,
        )
    except OSError as error:
        raise CodeComparisonError(f"Could not run Git diff: {error}") from error

    if result.returncode not in (0, 1):
        details = result.stderr.strip()
        message = f"Git diff failed with exit code {result.returncode}"
        if details:
            message = f"{message}: {details}"
        raise CodeComparisonError(message)
    return result.stdout


def _matching_moved_line_numbers(
    diff_text: str, previous_text: str, latest_text: str
) -> tuple[set[int], set[int]]:
    previous_contexts = _json_property_line_contexts(previous_text)
    latest_contexts = _json_property_line_contexts(latest_text)
    previous_moved: list[tuple[int, str, tuple[tuple[str, ...], str, str]]] = []
    latest_moved: list[tuple[int, str, tuple[tuple[str, ...], str, str]]] = []
    previous_line: int | None = None
    latest_line: int | None = None

    for raw_line in diff_text.splitlines():
        line = _ANSI_ESCAPE.sub("", raw_line)
        if line.startswith("@@"):
            match = _HUNK_HEADER.match(line)
            if match is None:
                raise CodeComparisonError(
                    f"Git produced an invalid unified diff hunk: {line}"
                )
            previous_line = int(match.group(1))
            latest_line = int(match.group(3))
        elif previous_line is None or latest_line is None:
            continue
        elif line.startswith(" "):
            previous_line += 1
            latest_line += 1
        elif line.startswith("-"):
            context = previous_contexts.get(previous_line)
            if _has_ansi_color(raw_line, 35) and context is not None:
                previous_moved.append(
                    (previous_line, line[1:].lstrip(" \t"), context)
                )
            previous_line += 1
        elif line.startswith("+"):
            context = latest_contexts.get(latest_line)
            if _has_ansi_color(raw_line, 36) and context is not None:
                latest_moved.append((latest_line, line[1:].lstrip(" \t"), context))
            latest_line += 1

    new_by_content: dict[
        tuple[str, tuple[tuple[str, ...], str, str]], list[int]
    ] = defaultdict(list)
    for line_number, content, context in latest_moved:
        new_by_content[(content, context)].append(line_number)
    previous_numbers: set[int] = set()
    latest_numbers: set[int] = set()
    for line_number, content, context in previous_moved:
        matching_lines = new_by_content.get((content, context))
        if matching_lines:
            previous_numbers.add(line_number)
            latest_numbers.add(matching_lines.pop(0))
    return previous_numbers, latest_numbers


def _json_property_line_contexts(
    text: str,
) -> dict[int, tuple[tuple[str, ...], str, str]]:
    decoder = json.JSONDecoder()
    line_starts = [0]
    line_starts.extend(
        index + 1
        for index, character in enumerate(text)
        if character == "\n"
    )
    properties: list[
        tuple[int, int, int, tuple[tuple[str, ...], str, str]]
    ] = []
    position = 0

    def skip_whitespace() -> None:
        nonlocal position
        while position < len(text) and text[position].isspace():
            position += 1

    def parse_value(path: tuple[str, ...]):
        nonlocal position
        skip_whitespace()
        if position >= len(text):
            raise ValueError(f"Expected a JSON value at character {position}.")

        if text[position] == "{":
            position += 1
            value = {}
            skip_whitespace()
            if position < len(text) and text[position] == "}":
                position += 1
                return value

            while True:
                skip_whitespace()
                key_start = position
                key, position = decoder.raw_decode(text, position)
                if not isinstance(key, str):
                    raise ValueError(
                        f"Expected a JSON object key at character {key_start}."
                    )
                skip_whitespace()
                if position >= len(text) or text[position] != ":":
                    raise ValueError(
                        f"Expected ':' after JSON key at character {position}."
                    )
                position += 1
                child_path = path + (f"key:{key}",)
                child_value = parse_value(child_path)
                value[key] = child_value
                properties.append(
                    (
                        key_start,
                        position,
                        len(child_path),
                        (
                            path,
                            key,
                            json.dumps(
                                child_value,
                                sort_keys=True,
                                separators=(",", ":"),
                                ensure_ascii=False,
                            ),
                        ),
                    )
                )
                skip_whitespace()
                if position < len(text) and text[position] == "}":
                    position += 1
                    return value
                if position >= len(text) or text[position] != ",":
                    raise ValueError(
                        f"Expected ',' or '}}' at character {position}."
                    )
                position += 1

        if text[position] == "[":
            position += 1
            value = []
            skip_whitespace()
            if position < len(text) and text[position] == "]":
                position += 1
                return value

            while True:
                child_path = path + (f"index:{len(value)}",)
                value.append(parse_value(child_path))
                skip_whitespace()
                if position < len(text) and text[position] == "]":
                    position += 1
                    return value
                if position >= len(text) or text[position] != ",":
                    raise ValueError(
                        f"Expected ',' or ']' at character {position}."
                    )
                position += 1

        value, position = decoder.raw_decode(text, position)
        return value

    try:
        parse_value(())
        skip_whitespace()
        if position != len(text):
            raise ValueError(f"Unexpected JSON content at character {position}.")
    except (json.JSONDecodeError, ValueError) as error:
        raise CodeComparisonError(
            f"Could not validate JSON moved-line candidates: {error}"
        ) from error

    line_contexts: dict[
        int, list[tuple[int, tuple[tuple[str, ...], str, str]]]
    ] = defaultdict(list)
    for start, end, depth, context in properties:
        first_line = bisect_right(line_starts, start)
        last_line = bisect_right(line_starts, max(start, end - 1))
        for line_number in range(first_line, last_line + 1):
            line_contexts[line_number].append((depth, context))

    resolved_contexts = {}
    for line_number, contexts in line_contexts.items():
        deepest = max(depth for depth, _ in contexts)
        deepest_contexts = {
            context for depth, context in contexts if depth == deepest
        }
        if len(deepest_contexts) == 1:
            resolved_contexts[line_number] = next(iter(deepest_contexts))
    return resolved_contexts


def _has_ansi_color(line: str, color_code: int) -> bool:
    return any(
        color_code in {
            int(code)
            for code in sequence.split(";")
            if code.isdigit()
        }
        for sequence in re.findall(r"\x1b\[([0-9;]*)m", line)
    )


def _clean_unified_diff(
    git_output: str, previous_label: str, latest_label: str
) -> str:
    lines = [
        _ANSI_ESCAPE.sub("", line)
        for line in git_output.splitlines(keepends=True)
    ]
    old_header = next(
        (index for index, line in enumerate(lines) if line.startswith("--- ")),
        None,
    )
    if old_header is None:
        return ""
    if old_header + 1 >= len(lines) or not lines[old_header + 1].startswith("+++ "):
        raise CodeComparisonError("Git output is missing its unified diff headers.")
    body = lines[old_header + 2 :]
    return f"--- {previous_label}\n+++ {latest_label}\n" + "".join(body)


def _list_javascript_files(root: Path) -> dict[str, Path]:
    return {
        path.relative_to(root).as_posix(): path
        for path in root.rglob("*")
        if path.is_file()
        and not path.is_symlink()
        and PurePosixPath(path.name).suffix.lower() in CODE_COMPARISON_EXTENSIONS
        and not is_excluded_directory_path(path.relative_to(root).as_posix())
    }
