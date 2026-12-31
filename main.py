import argparse
import errno
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, TypeVar

from packaging.version import InvalidVersion, Version
import requests

from config import (
    CODE_DIFFS_DIR,
    COMPARISON_OUTPUT_DIR,
    COMPARISON_REPORTS_DIR,
    CVE_CHANGES_DIR,
    DOCUMENT_REVISION,
    DOCKER_IMAGES_DIR,
    EXTRACTED_DIR,
    FORMATTED_DIR,
)
from modules.cve_analyser import CVEAnalysisError, analyse_cve_changes
from modules.docker_manager import (
    DockerManagerError,
    download_and_save_images,
    ensure_docker_running,
    get_image_archive_path,
    shutdown_docker_desktop,
)
from modules.extraction import (
    FilesystemExtractionError,
    extract_release_filesystems,
)
from modules.directory_comparator import (
    ComparisonResult,
    DirectoryChanges,
    DirectoryComparisonError,
    compare_directories,
    get_version_directory,
    write_comparison_report,
)
from modules.js_formatter import (
    JavaScriptFormattingError,
    format_modified_javascript,
)
from modules.code_comparator import (
    CodeChangeKind,
    CodeComparisonError,
    compare_formatted_javascript,
)
from modules.document_generator import (
    DocumentGenerationError,
    generate_comparison_document,
)
from modules.release_notes import (
    Release,
    ReleaseNotesError,
    get_available_releases,
    get_latest_releases,
)


MAX_PHASE_ATTEMPTS = 3
PHASE_RETRY_DELAY_SECONDS = 5
_T = TypeVar("_T")

RELEASE_CONTEXT_PATH = DOCKER_IMAGES_DIR / "release_context.json"


def retry_phase(phase_number: int, operation: Callable[[], _T]) -> _T:
    """Run one phase operation, retrying only errors classified as transient."""
    for attempt in range(1, MAX_PHASE_ATTEMPTS + 1):
        logging.info(
            "Phase %d attempt %d/%d",
            phase_number,
            attempt,
            MAX_PHASE_ATTEMPTS,
        )
        try:
            return operation()
        except Exception as error:
            retryable = _is_retryable_phase_error(phase_number, error)
            if retryable and attempt < MAX_PHASE_ATTEMPTS:
                logging.warning(
                    "Phase %d attempt %d/%d failed; retrying in %d seconds: %s",
                    phase_number,
                    attempt,
                    MAX_PHASE_ATTEMPTS,
                    PHASE_RETRY_DELAY_SECONDS,
                    error,
                )
                time.sleep(PHASE_RETRY_DELAY_SECONDS)
                continue

            logging.error(
                "Phase %d attempt %d/%d failed%s: %s",
                phase_number,
                attempt,
                MAX_PHASE_ATTEMPTS,
                " permanently" if not retryable else "",
                error,
            )
            raise

    raise RuntimeError("Retry loop exited without returning or raising.")


def _is_retryable_phase_error(phase_number: int, error: Exception) -> bool:
    error_text = str(error).lower()
    if any(
        permanent_marker in error_text
        for permanent_marker in (
            "does not exist",
            "does not match",
            "not found",
            "missing from",
            "duplicate",
            "invalid",
            "must not overwrite",
            "must contain",
            "did not report",
            "could not read release metadata",
            "docker cli was not found",
            "docker desktop was not found",
            "could not launch docker desktop",
            "did not become ready within",
            "could not replace extracted filesystem directories",
            "could not replace code diffs",
        )
    ):
        return False

    if phase_number == 1 and isinstance(error, ReleaseNotesError):
        return error_text.startswith("could not retrieve release notes:")

    if phase_number == 2 and isinstance(error, DockerManagerError):
        if "docker command failed" in error_text and "docker rm" not in error_text:
            return True

    if phase_number == 3 and isinstance(error, FilesystemExtractionError):
        if (
            error.retry_safe
            and "docker command failed" in error_text
            and "docker rm" not in error_text
        ):
            return True

    if phase_number == 6 and isinstance(error, CodeComparisonError):
        if "could not read formatted javascript" not in error_text:
            return False

    if phase_number == 9 and isinstance(error, DocumentGenerationError):
        if "could not generate word report" not in error_text:
            return False

    if phase_number == 7 and not isinstance(error, CVEAnalysisError):
        return False
    if phase_number == 4 and not isinstance(error, DirectoryComparisonError):
        return False
    if phase_number == 6 and not isinstance(error, CodeComparisonError):
        return False
    if phase_number == 9 and not isinstance(error, DocumentGenerationError):
        return False
    if phase_number == 5:
        if not isinstance(error, JavaScriptFormattingError) or not error.retry_safe:
            return False

    cause = error
    while cause is not None:
        if phase_number == 1 and isinstance(cause, requests.RequestException):
            return True
        if phase_number in (2, 3, 7) and isinstance(
            cause, subprocess.CalledProcessError
        ):
            return "docker rm" not in error_text
        if isinstance(cause, OSError):
            if cause.errno in {
                errno.EAGAIN,
                errno.EBUSY,
                errno.EINTR,
                errno.ENETDOWN,
                errno.ENETRESET,
                errno.ENETUNREACH,
                errno.ETIMEDOUT,
                errno.ECONNABORTED,
                errno.ECONNREFUSED,
                errno.ECONNRESET,
            }:
                return True
            if getattr(cause, "winerror", None) in {32, 33, 170}:
                return True
        cause = cause.__cause__ or cause.__context__

    return False


def _save_release_context(latest: Release, previous: Release) -> None:
    payload = {
        "latest": {
            "version": str(latest.version),
            "image_reference": latest.image_reference,
            "digest": latest.digest,
        },
        "previous": {
            "version": str(previous.version),
            "image_reference": previous.image_reference,
            "digest": previous.digest,
        },
    }
    temporary_path = None
    try:
        RELEASE_CONTEXT_PATH.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(
            prefix=".release-context-", suffix=".tmp", dir=RELEASE_CONTEXT_PATH.parent
        )
        os.close(descriptor)
        temporary_path = Path(name)
        temporary_path.write_text(json.dumps(
            payload, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary_path, RELEASE_CONTEXT_PATH)
    except OSError as error:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise ValueError(
            f"Could not save release metadata required for standalone phases: {error}"
        ) from error


def _load_release_context() -> tuple[Release, Release] | None:
    if not RELEASE_CONTEXT_PATH.is_file():
        return None
    try:
        data = json.loads(RELEASE_CONTEXT_PATH.read_text(encoding="utf-8"))
        releases = []
        for label in ("latest", "previous"):
            item = data[label]
            releases.append(
                Release(
                    version=Version(item["version"]),
                    image_reference=item["image_reference"],
                    digest=item["digest"],
                )
            )
    except (OSError, json.JSONDecodeError, KeyError, TypeError, InvalidVersion) as error:
        raise ValueError(
            f"Could not read release metadata at {RELEASE_CONTEXT_PATH}: {error}"
        ) from error
    return releases[0], releases[1]


def _select_release_pair(available_releases: list[Release]) -> tuple[Release, Release]:
    """Prompt for an older and newer release, returning them in that order."""
    while True:
        print("\nAvailable SGTM versions:")
        for index, release in enumerate(available_releases, start=1):
            print(f"{index}. {release.version}")

        def select_release(prompt: str) -> int:
            while True:
                selection = input(prompt).strip()
                try:
                    index = int(selection)
                except ValueError:
                    print("Enter a valid number from the list.")
                    continue
                if index < 1 or index > len(available_releases):
                    print(f"Enter a number between 1 and {len(available_releases)}.")
                    continue
                return index - 1

        older_index = select_release("Select the older version by number: ")
        newer_index = select_release("Select the newer version by number: ")
        if newer_index == older_index:
            print("Select two different versions.")
            continue

        older, newer = available_releases[older_index], available_releases[newer_index]
        if older.version >= newer.version:
            print("The older version must be lower than the newer version.")
            continue
        print(f"\nOlder version: {older.version}")
        print(f"Newer version: {newer.version}")
        while True:
            confirmation = input("Compare these versions? [y/n]: ").strip().lower()
            if confirmation in {"y", "yes"}:
                return older, newer
            if confirmation in {"n", "no"}:
                break
            print("Enter 'y' to confirm or 'n' to choose again.")


def _versions_from_comparison_report() -> tuple[str, str] | None:
    if not COMPARISON_REPORTS_DIR.is_dir():
        return None
    report_paths = sorted(
        COMPARISON_REPORTS_DIR.glob("*.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not report_paths:
        return None
    report_path = report_paths[0]
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
        return str(data["previous_version"]), str(data["latest_version"])
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as error:
        raise ValueError(
            f"Could not read version information from comparison report "
            f"{report_path}: {error}"
        ) from error


def _versions_from_release_context() -> tuple[str, str] | None:
    releases = _load_release_context()
    if releases is None:
        return None
    latest, previous = releases
    return str(previous.version), str(latest.version)


def _versions_from_directories(
    directory: Path, prefix: str
) -> tuple[str, str] | None:
    if not directory.is_dir():
        return None
    versions = []
    for path in directory.iterdir():
        name = path.name
        if prefix == "version_" and path.is_dir() and name.startswith(prefix):
            candidate = name[len(prefix):]
        elif (
            prefix == "gtm-"
            and path.is_file()
            and name.startswith(prefix)
            and name.endswith(".tar")
        ):
            candidate = name[len(prefix): -len(".tar")]
        else:
            continue
        try:
            versions.append(Version(candidate))
        except InvalidVersion:
            continue
    versions.sort(reverse=True)
    if len(versions) < 2:
        return None
    return str(versions[1]), str(versions[0])


def _resolve_versions(fallback_directory: Path | None = None) -> tuple[str, str]:
    if fallback_directory is not None:
        versions = _versions_from_directories(
            fallback_directory,
            "gtm-" if fallback_directory == DOCKER_IMAGES_DIR else "version_",
        )
        if versions is not None:
            return versions
    report_versions = _versions_from_comparison_report()
    if report_versions is not None:
        return report_versions
    releases = _load_release_context()
    if releases is not None:
        latest, previous = releases
        return str(previous.version), str(latest.version)
    raise ValueError(
        "Could not determine the SGTM version pair from existing release metadata "
        "or comparison outputs. Run `python main.py` first."
    )


def _load_comparison_report(
    previous_version: str, latest_version: str
) -> ComparisonResult:
    report_path = (
        COMPARISON_REPORTS_DIR / f"{previous_version}_to_{latest_version}.json"
    )
    if not report_path.is_file():
        raise ValueError(
            f"Phase 5 requires the Phase 4 comparison report, but it is missing: "
            f"{report_path}. Run `python main.py --compare-filesystems` first."
        )
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
        directories = data["directories"]
        return ComparisonResult(
            by_directory={
                directory: DirectoryChanges(
                    added=tuple(changes["added"]),
                    deleted=tuple(changes["deleted"]),
                    modified=tuple(changes["modified"]),
                    unchanged=tuple(changes.get("unchanged", ())),
                )
                for directory, changes in directories.items()
            }
        )
    except (
        OSError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        AttributeError,
    ) as error:
        raise ValueError(
            f"Could not read comparison report {report_path}: {error}"
        ) from error


def _run_workflow() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compare SGTM container versions. By default, the latest two "
            "releases are selected automatically."
        )
    )
    parser.add_argument(
        "--select-versions",
        action="store_true",
        help=(
            "Interactively select two releases before running the complete workflow. "
            "Without this option, the latest two releases are selected."
        ),
    )
    phase_arguments = (
        (
            1,
            "get_release_info",
            "--get-release-info",
            "Retrieve the latest two releases and save their image metadata.",
        ),
        (
            2,
            "download_images",
            "--download-images",
            "Pull the latest two images and save them as TAR archives.",
        ),
        (
            3,
            "extract_filesystems",
            "--extract-filesystems",
            "Export and extract the latest two image filesystems without starting containers.",
        ),
        (
            4,
            "compare_filesystems",
            "--compare-filesystems",
            "Compare extracted files and report only changes.",
        ),
        (
            5,
            "format_changed_js",
            "--format-changed-js",
            "Format modified JavaScript and JSON files into separate versioned copies.",
        ),
        (
            6,
            "compare_code",
            "--compare-code",
            "Compare formatted JavaScript and JSON copies and save unified diffs.",
        ),
        (
            7,
            "analyse_cve_changes",
            "--analyse-cve-changes",
            "Scan the existing image archives and compare package-level CVE findings.",
        ),
        (
            9,
            "generate_document",
            "--generate-document",
            "Generate a Word report from the comparison JSON and code diffs.",
        ),
    )
    for _, attribute, option, help_text in phase_arguments:
        parser.add_argument(option, action="store_true",
                            help=help_text, dest=attribute)
    arguments = parser.parse_args()

    selected_phases = [
        phase_number
        for phase_number, attribute, _, _ in phase_arguments
        if getattr(arguments, attribute)
    ]
    if len(selected_phases) > 1:
        parser.error("Select only one individual phase argument.")
    if arguments.select_versions and selected_phases:
        parser.error("--select-versions cannot be combined with an individual phase argument.")
    run_all = not selected_phases
    selected_phase = selected_phases[0] if selected_phases else None

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    releases: tuple[Release, Release] | None = None
    archive_paths: list[Path] | None = None
    if run_all or selected_phase == 1:
        logging.info("========== Phase 1: Retrieve release information ==========")

        def retrieve_release_context() -> tuple[Release, Release]:
            if run_all and arguments.select_versions:
                available_releases = get_available_releases()
                if len(available_releases) < 2:
                    raise ReleaseNotesError(
                        "Expected at least 2 valid releases, "
                        f"found {len(available_releases)}."
                    )
                previous_release, latest_release = _select_release_pair(
                    available_releases
                )
            else:
                latest_release, previous_release = get_latest_releases()
            _save_release_context(latest_release, previous_release)
            return latest_release, previous_release

        try:
            latest, previous = retry_phase(1, retrieve_release_context)
        except (ReleaseNotesError, ValueError) as error:
            logging.error("Phase 1 failed: %s", error)
            return 1

        releases = (latest, previous)
        for label, release in (("Latest", latest), ("Previous", previous)):
            logging.info("%s SGTM version detected: %s",
                         label, release.version)
            logging.debug(
                "%s release SHA256 %s | image %s",
                label,
                release.digest,
                release.image_reference,
            )
        logging.info("Phase 1 completed successfully.")
        if selected_phase == 1:
            return 0

    if selected_phase == 2:
        try:
            releases = _load_release_context()
            if releases is None:
                raise ValueError(
                    f"Digest-pinned release metadata is missing: {RELEASE_CONTEXT_PATH}. "
                    "Run `python main.py` once before running Phase 2 by itself."
                )
        except ValueError as error:
            logging.error("Phase 2 failed: %s", error)
            return 1

    if selected_phase == 7:
        try:
            releases = _load_release_context()
            if releases is None:
                raise ValueError(
                    f"Digest-pinned release metadata is missing: "
                    f"{RELEASE_CONTEXT_PATH}. Run Phase 1 before Phase 7."
                )
        except ValueError as error:
            logging.error("Phase 7 failed: %s", error)
            return 1

    if selected_phase == 3 and releases is None:
        try:
            releases = _load_release_context()
            if releases is None:
                previous_version, latest_version = _resolve_versions(
                    DOCKER_IMAGES_DIR)
                releases = (
                    Release(Version(latest_version), "", ""),
                    Release(Version(previous_version), "", ""),
                )
        except ValueError as error:
            logging.error("Phase 3 failed: %s", error)
            return 1

    versions: tuple[str, str] | None = None
    if selected_phase == 4:
        try:
            versions = _versions_from_release_context()
            if versions is None:
                versions = _resolve_versions(EXTRACTED_DIR)
        except ValueError as error:
            logging.error("Phase %d failed: %s", selected_phase, error)
            return 1
    elif selected_phase in (5, 6, 9):
        try:
            versions = _versions_from_release_context()
            if versions is None:
                versions = _versions_from_comparison_report()
            if versions is None:
                raise ValueError(
                    "The Phase 4 comparison report is missing. Run "
                    "`python main.py --compare-filesystems` first."
                )
        except ValueError as error:
            logging.error("Phase %d failed: %s", selected_phase, error)
            return 1
    if releases is not None:
        latest, previous = releases
        versions = (str(previous.version), str(latest.version))

    if run_all or selected_phase == 2:
        logging.info("========== Phase 2: Download Docker images ==========")

        def download_images():
            ensure_docker_running()
            return download_and_save_images(list(releases or ()))

        try:
            archive_paths = retry_phase(2, download_images)
        except DockerManagerError as error:
            logging.error("Phase 2 failed: %s", error)
            return 1
        for archive_path in archive_paths:
            logging.debug("Created Docker archive: %s", archive_path)
        logging.info("Phase 2 completed successfully.")

    if run_all or selected_phase == 3:
        logging.info("========== Phase 3: Extract filesystems ==========")

        def extract_filesystems():
            ensure_docker_running()
            return extract_release_filesystems(list(releases or ()))

        try:
            extracted_paths = retry_phase(3, extract_filesystems)
        except (DockerManagerError, FilesystemExtractionError) as error:
            logging.error("Phase 3 failed: %s", error)
            return 1
        for extracted_path in extracted_paths:
            logging.debug("Extracted filesystem: %s", extracted_path)
        logging.info("Phase 3 completed successfully.")

    comparison = None
    if run_all or selected_phase == 4:
        if versions is None:
            logging.error(
                "Phase 4 failed: version information is unavailable.")
            return 1
        previous_version, latest_version = versions
        logging.info("========== Phase 4: Compare filesystems ==========")

        def compare_filesystems():
            result = compare_directories(
                get_version_directory(previous_version),
                get_version_directory(latest_version),
            )
            report = write_comparison_report(
                result, previous_version, latest_version
            )
            return result, report

        try:
            comparison, report_path = retry_phase(4, compare_filesystems)
        except DirectoryComparisonError as error:
            logging.error("Phase 4 failed: %s", error)
            return 1
        added_count = sum(
            len(changes.added) for changes in comparison.by_directory.values()
        )
        deleted_count = sum(
            len(changes.deleted) for changes in comparison.by_directory.values()
        )
        modified_count = sum(
            len(changes.modified) for changes in comparison.by_directory.values()
        )
        logging.info(
            "Filesystem changes: %d added, %d deleted, %d modified",
            added_count,
            deleted_count,
            modified_count,
        )
        logging.debug("Complete per-file results: %s", report_path)
        logging.info("Phase 4 completed successfully.")

    if selected_phase == 5:
        if versions is None:
            logging.error(
                "Phase 5 failed: version information is unavailable.")
            return 1
        previous_version, latest_version = versions
        try:
            comparison = _load_comparison_report(
                previous_version, latest_version)
        except ValueError as error:
            logging.error("Phase 5 failed: %s", error)
            return 1

    if run_all or selected_phase == 5:
        if comparison is None or versions is None:
            logging.error("Phase 5 failed: comparison report is unavailable.")
            return 1
        previous_version, latest_version = versions
        for label, version in (
            ("previous", previous_version),
            ("latest", latest_version),
        ):
            source_directory = get_version_directory(version)
            if not source_directory.is_dir():
                logging.error(
                    "Phase 5 requires the Phase 3 %s extracted filesystem, "
                    "but it is missing: %s",
                    label,
                    source_directory,
                )
                return 1
        logging.info(
            "========== Phase 5: Format changed code files ==========")

        def format_javascript():
            return format_modified_javascript(
                comparison,
                get_version_directory(previous_version),
                get_version_directory(latest_version),
                previous_version,
                latest_version,
            )

        try:
            formatted_pairs = retry_phase(5, format_javascript)
        except JavaScriptFormattingError as error:
            logging.error("Phase 5 failed: %s", error)
            return 1
        logging.info(
            "Formatted %d modified code-file pairs", len(formatted_pairs)
        )
        logging.info("Phase 5 completed successfully.")

    if run_all or selected_phase == 6:
        if versions is None:
            logging.error(
                "Phase 6 failed: version information is unavailable.")
            return 1
        previous_version, latest_version = versions
        for label, version in (
            ("previous", previous_version),
            ("latest", latest_version),
        ):
            formatted_directory = get_version_directory(version, FORMATTED_DIR)
            if not formatted_directory.is_dir():
                logging.error(
                    "Phase 6 requires the Phase 5 %s formatted output, "
                    "but it is missing: %s",
                    label,
                    formatted_directory,
                )
                return 1
        logging.info("========== Phase 6: Compare formatted code ==========")

        def compare_code():
            return compare_formatted_javascript(
                get_version_directory(previous_version, FORMATTED_DIR),
                get_version_directory(latest_version, FORMATTED_DIR),
                previous_version,
                latest_version,
            )

        try:
            code_result = retry_phase(6, compare_code)
        except CodeComparisonError as error:
            logging.error("Phase 6 failed: %s", error)
            return 1
        code_change_count = sum(
            file_result.kind is CodeChangeKind.CODE_CHANGED
            for file_result in code_result.files
        )
        formatting_only_count = sum(
            file_result.kind is CodeChangeKind.FORMATTING_ONLY
            for file_result in code_result.files
        )
        logging.info(
            "Compared %d code files: %d code changes, %d formatting only",
            len(code_result.files),
            code_change_count,
            formatting_only_count,
        )
        for file_result in code_result.files:
            if file_result.kind is CodeChangeKind.CODE_CHANGED:
                logging.debug(
                    "Code changed: %s (+%d/-%d lines), diff: %s",
                    file_result.relative_path,
                    file_result.added_lines,
                    file_result.removed_lines,
                    file_result.diff_path,
                )
            else:
                logging.debug(
                    "Formatting/minification-only difference: %s",
                    file_result.relative_path,
                )
        logging.info("Phase 6 completed successfully.")

    if run_all or selected_phase == 7:
        if releases is None:
            logging.error("Phase 7 failed: release information is unavailable.")
            return 1
        if archive_paths is None:
            latest, previous = releases
            archive_paths = [
                get_image_archive_path(latest),
                get_image_archive_path(previous),
            ]
        if len(archive_paths) != 2:
            logging.error(
                "Phase 7 failed: expected two existing Docker image archives."
            )
            return 1
        latest, previous = releases
        logging.info("========== Phase 7: Analyse CVE changes ==========")

        def analyse_cves():
            ensure_docker_running()
            return analyse_cve_changes(
                previous,
                latest,
                archive_paths[1],
                archive_paths[0],
            )

        try:
            cve_comparison = retry_phase(7, analyse_cves)
        except (CVEAnalysisError, DockerManagerError) as error:
            logging.error("Phase 7 failed: %s", error)
            return 1
        logging.info(
            "CVE findings: %d new, %d fixed, %d unchanged",
            len(cve_comparison.new_findings),
            len(cve_comparison.fixed_findings),
            len(cve_comparison.unchanged_findings),
        )
        logging.info("Phase 7 completed successfully.")

    if run_all or selected_phase == 9:
        if versions is None:
            logging.error(
                "Phase 9 failed: version information is unavailable.")
            return 1
        previous_version, latest_version = versions
        logging.info("========== Phase 9: Generate Word report ==========")
        comparison_name = f"{previous_version}_to_{latest_version}"
        output_path = COMPARISON_OUTPUT_DIR / (
            f"sgtm-changes {previous_version} to {latest_version} "
            f"V{DOCUMENT_REVISION}.docx"
        )
        report_path = COMPARISON_REPORTS_DIR / f"{comparison_name}.json"
        diff_directory = CODE_DIFFS_DIR / comparison_name
        cve_comparison_path = CVE_CHANGES_DIR / "cve_comparison.json"
        if not report_path.is_file():
            logging.error(
                "Phase 9 requires the Phase 4 comparison report, but it is missing: %s",
                report_path,
            )
            return 1
        if not diff_directory.is_dir():
            logging.error(
                "Phase 9 requires the Phase 6 code diff output, but it is missing: %s",
                diff_directory,
            )
            return 1
        if not cve_comparison_path.is_file():
            logging.error(
                "Phase 9 requires the Phase 7 CVE comparison, but it is missing: %s",
                cve_comparison_path,
            )
            return 1
        try:
            document_path = retry_phase(
                9,
                lambda: generate_comparison_document(
                    report_path,
                    diff_directory,
                    previous_version,
                    latest_version,
                    output_path,
                    cve_comparison_path=cve_comparison_path,
                ),
            )
        except DocumentGenerationError as error:
            logging.error("Phase 9 failed: %s", error)
            return 1
        logging.info("Word report successfully generated: %s", document_path)
        logging.info("Phase 9 completed successfully.")

    return 0


def main() -> int:
    try:
        return _run_workflow()
    finally:
        shutdown_docker_desktop()


if __name__ == "__main__":
    sys.exit(main())
