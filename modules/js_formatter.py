#js_formatter.py
import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from config import (
    CODE_DIFF_EXCLUDED_DIRECTORIES,
    FORMATTED_DIR,
    JAVASCRIPT_EXTENSIONS,
)
from modules.directory_comparator import ComparisonResult

logger = logging.getLogger(__name__)

_PRETTIER_BATCH_SIZE = 40


class JavaScriptFormattingError(Exception):
    """Raised when modified JavaScript files cannot be formatted safely."""

    def __init__(self, message: str, *, retry_safe: bool = False) -> None:
        super().__init__(message)
        self.retry_safe = retry_safe


@dataclass(frozen=True)
class FormattedFilePair:
    relative_path: str
    previous_path: Path
    latest_path: Path


def format_modified_javascript(
    comparison: ComparisonResult,
    previous_directory: Path,
    latest_directory: Path,
    previous_version: str,
    latest_version: str,
    output_directory: Path = FORMATTED_DIR,
) -> list[FormattedFilePair]:
    """Regenerate formatted JavaScript copies in separate versioned trees."""
    relative_paths = get_modified_javascript_paths(comparison)
    previous_output = output_directory / f"version_{previous_version}"
    latest_output = output_directory / f"version_{latest_version}"
    if previous_output == latest_output:
        raise JavaScriptFormattingError(
            "Previous and latest versions produce the same formatted directory."
        )

    try:
        output_directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise JavaScriptFormattingError(
            f"Could not create formatted output directory {output_directory}: {error}"
        ) from error

    previous_copies: list[Path] = []
    latest_copies: list[Path] = []
    replacement_started = False

    try:
        with tempfile.TemporaryDirectory(
            prefix=".sgtm-format-", dir=output_directory
        ) as staging_name:
            staging_directory = Path(staging_name)
            staged_previous = staging_directory / previous_output.name
            staged_latest = staging_directory / latest_output.name
            staged_previous.mkdir()
            staged_latest.mkdir()

            for relative_path in relative_paths:
                previous_source = previous_directory / PurePosixPath(relative_path)
                latest_source = latest_directory / PurePosixPath(relative_path)
                if not previous_source.is_file() or not latest_source.is_file():
                    raise JavaScriptFormattingError(
                        f"Modified file is missing from one version: {relative_path}"
                    )
                if previous_source.is_symlink() or latest_source.is_symlink():
                    logger.warning(
                        "Skipping modified JavaScript symlink: %s", relative_path
                    )
                    continue

                previous_copy = staged_previous / PurePosixPath(relative_path)
                latest_copy = staged_latest / PurePosixPath(relative_path)
                previous_copy.parent.mkdir(parents=True, exist_ok=True)
                latest_copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(previous_source, previous_copy)
                shutil.copy2(latest_source, latest_copy)
                previous_copies.append(previous_copy)
                latest_copies.append(latest_copy)

            if previous_copies:
                ignore_file = staging_directory / ".prettierignore"
                ignore_file.touch()
                prettier_command = [
                    *_prettier_command(),
                    "--ignore-path",
                    str(ignore_file),
                ]
                _format_copies(prettier_command, previous_copies)
                _format_copies(prettier_command, latest_copies)

            replacement_started = True
            _replace_formatted_directories(
                [
                    (staged_previous, previous_output),
                    (staged_latest, latest_output),
                ],
                staging_directory,
            )
    except Exception as error:
        if isinstance(error, JavaScriptFormattingError):
            raise
        raise JavaScriptFormattingError(
            f"Could not format modified JavaScript files: {error}",
            retry_safe=isinstance(error, OSError) and not replacement_started,
        ) from error

    formatted_pairs = [
        FormattedFilePair(
            relative_path,
            previous_output / PurePosixPath(relative_path),
            latest_output / PurePosixPath(relative_path),
        )
        for relative_path in relative_paths
        if (previous_output / PurePosixPath(relative_path)).is_file()
        and (latest_output / PurePosixPath(relative_path)).is_file()
    ]
    if not relative_paths:
        logger.debug("No modified JavaScript files found to format")
    logger.debug("Formatted %d modified JavaScript file pairs", len(formatted_pairs))
    return formatted_pairs


def _replace_formatted_directories(
    staged_directories: list[tuple[Path, Path]], staging_directory: Path
) -> None:
    replaced: list[tuple[Path, Path | None]] = []
    try:
        for index, (staged, destination) in enumerate(staged_directories):
            backup = None
            if destination.exists() or destination.is_symlink():
                backup = staging_directory / f"previous-{index}"
                os.replace(destination, backup)
            try:
                os.replace(staged, destination)
            except OSError:
                if backup is not None:
                    os.replace(backup, destination)
                raise
            replaced.append((destination, backup))
    except OSError:
        for destination, backup in reversed(replaced):
            if destination.is_dir() and not destination.is_symlink():
                shutil.rmtree(destination)
            else:
                destination.unlink(missing_ok=True)
            if backup is not None:
                os.replace(backup, destination)
        raise



def get_modified_javascript_paths(comparison: ComparisonResult) -> list[str]:
    excluded_directories = {
        directory.lower()
        for directory in CODE_DIFF_EXCLUDED_DIRECTORIES
    }

    paths = {
        path
        for changes in comparison.by_directory.values()
        for path in changes.modified
        if (
            PurePosixPath(path).suffix.lower() in JAVASCRIPT_EXTENSIONS
            and not any(
                part.lower() in excluded_directories
                for part in PurePosixPath(path).parts
            )
        )
    }

    return sorted(paths)


def _prettier_command() -> list[str]:
    node_executable = shutil.which("node")
    prettier_cli = Path(__file__).resolve().parents[1] / "node_modules" / "prettier" / "bin" / "prettier.cjs"
    if node_executable is None:
        raise JavaScriptFormattingError(
            "Node.js was not found on PATH. Install Node.js before formatting."
        )
    if not prettier_cli.is_file():
        raise JavaScriptFormattingError(
            "Project-local Prettier was not found. Run 'npm install' in the project root."
        )
    return [node_executable, str(prettier_cli), "--write"]


def _format_copies(prettier_command: list[str], paths: list[Path]) -> None:
    for batch_start in range(0, len(paths), _PRETTIER_BATCH_SIZE):
        batch = paths[batch_start : batch_start + _PRETTIER_BATCH_SIZE]
        command = [*prettier_command, *(str(path) for path in batch)]
        try:
            result = subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError as error:
            raise JavaScriptFormattingError(
                "Could not start Node.js. Check that the Node.js executable is on PATH."
            ) from error
        except subprocess.CalledProcessError as error:
            details = error.stderr.strip() if error.stderr else ""
            message = (
                f"Prettier failed for a batch of {len(batch)} files "
                f"with exit code {error.returncode}"
            )
            if details:
                message = f"{message}: {details}"
            raise JavaScriptFormattingError(message) from error

        if result.stdout:
            logger.debug("%s", result.stdout.strip())