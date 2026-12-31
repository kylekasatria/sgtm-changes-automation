import copy
import logging
import os
import posixpath
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path

from config import DOCKER_IMAGES_DIR, EXTRACTED_DIR, TEMP_DIR
from modules.docker_manager import get_image_archive_path
from modules.release_notes import Release

logger = logging.getLogger(__name__)


class FilesystemExtractionError(Exception):
    """Raised when a container filesystem cannot be exported or extracted."""

    def __init__(self, message: str, *, retry_safe: bool = False) -> None:
        super().__init__(message)
        self.retry_safe = retry_safe


def extract_release_filesystems(
    releases: list[Release],
    extracted_directory: Path = EXTRACTED_DIR,
    temporary_directory: Path = TEMP_DIR,
    image_archive_directory: Path = DOCKER_IMAGES_DIR,
) -> list[Path]:
    """Load downloaded archives and export their filesystems without starting containers."""
    if not releases:
        raise ValueError("At least one release is required")

    destinations = [
        extracted_directory / f"version_{release.version}" for release in releases
    ]
    if len(set(destinations)) != len(destinations):
        raise FilesystemExtractionError("The releases produce duplicate directories.")

    try:
        extracted_directory.mkdir(parents=True, exist_ok=True)
        temporary_directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise FilesystemExtractionError(
            f"Could not prepare extraction directories: {error}"
        ) from error

    try:
        with tempfile.TemporaryDirectory(
            prefix=".sgtm-extraction-", dir=extracted_directory
        ) as staging_name:
            staging_directory = Path(staging_name)
            staged_destinations = [
                staging_directory / destination.name for destination in destinations
            ]
            for release, staged_destination in zip(releases, staged_destinations):
                archive_path = get_image_archive_path(
                    release, image_archive_directory
                )
                if not archive_path.is_file():
                    raise FilesystemExtractionError(
                        f"Docker image archive does not exist: {archive_path}"
                    )
                _extract_one_release(
                    release,
                    archive_path,
                    staged_destination,
                    temporary_directory,
                )
            _replace_extracted_directories(
                staged_destinations, destinations, staging_directory
            )
    except FilesystemExtractionError:
        raise
    except OSError as error:
        raise FilesystemExtractionError(
            f"Could not replace extracted filesystem directories: {error}"
        ) from error

    for destination in destinations:
        logger.debug("Extracted filesystem to %s", destination)

    return destinations


def _replace_extracted_directories(
    staged_destinations: list[Path],
    destinations: list[Path],
    staging_directory: Path,
) -> None:
    replaced: list[tuple[Path, Path | None]] = []
    try:
        for index, (staged, destination) in enumerate(
            zip(staged_destinations, destinations)
        ):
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


def _extract_one_release(
    release: Release,
    archive_path: Path,
    destination: Path,
    temporary_directory: Path,
) -> None:
    try:
        destination.mkdir()
    except OSError as error:
        raise FilesystemExtractionError(
            f"Could not create extracted directory {destination}: {error}"
        ) from error

    container_id = None
    operation_failed = False
    operation_error: Exception | None = None

    try:
        logger.debug("Loading Docker image archive: %s", archive_path)
        load_result = _run_docker(
            ["docker", "load", "--input", str(archive_path)],
            capture_output=True,
        )
        loaded_image = _loaded_image_reference(load_result.stdout, release)
        container_id = _create_container(release, loaded_image)
        with tempfile.TemporaryDirectory(
            prefix=f"gtm-{release.version}-", dir=temporary_directory
        ) as working_directory:
            exported_archive = Path(working_directory) / "filesystem.tar"
            _run_docker(
                [
                    "docker",
                    "export",
                    "--output",
                    str(exported_archive),
                    container_id,
                ]
            )
            with tarfile.open(exported_archive, mode="r:*") as archive:
                archive.extractall(path=destination, filter=_rootfs_data_filter)
    except Exception as error:
        operation_failed = True
        operation_error = error
        shutil.rmtree(destination, ignore_errors=True)
        if isinstance(error, FilesystemExtractionError):
            raise
        raise FilesystemExtractionError(
            f"Could not extract SGTM {release.version} filesystem: {error}"
        ) from error
    finally:
        if container_id:
            try:
                _run_docker(["docker", "rm", container_id])
            except FilesystemExtractionError:
                if operation_failed:
                    if isinstance(operation_error, FilesystemExtractionError):
                        operation_error.retry_safe = False
                    logger.exception("Could not remove temporary container %s", container_id)
                else:
                    raise


def _rootfs_data_filter(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo:
    """Keep absolute rootfs links inside the extracted tree, then apply safety checks."""
    filtered_member = copy.copy(member)

    if member.issym() and member.linkname.startswith("/"):
        rootfs_target = posixpath.normpath(member.linkname.lstrip("/"))
        link_parent = posixpath.dirname(member.name) or "."
        filtered_member.linkname = posixpath.relpath(rootfs_target, link_parent)
    elif member.islnk() and member.linkname.startswith("/"):
        filtered_member.linkname = posixpath.normpath(member.linkname.lstrip("/"))

    return tarfile.data_filter(filtered_member, destination)


def _loaded_image_reference(output: str, release: Release) -> str:
    for line in output.splitlines():
        for prefix in ("Loaded image: ", "Loaded image ID: "):
            if line.startswith(prefix):
                image_reference = line.removeprefix(prefix).strip()
                if image_reference:
                    return image_reference
    raise FilesystemExtractionError(
        f"Docker did not report a loaded image for SGTM {release.version}."
    )


def _create_container(release: Release, image_reference: str) -> str:
    container_name = f"sgtm-extract-{release.version}-{uuid.uuid4().hex[:8]}"
    result = _run_docker(
        [
            "docker",
            "create",
            "--pull=never",
            "--name",
            container_name,
            image_reference,
        ],
        capture_output=True,
    )
    container_id = result.stdout.strip()
    if not container_id:
        raise FilesystemExtractionError(
            f"Docker did not return a container ID for SGTM {release.version}."
        )
    return container_id


def _run_docker(
    command: list[str], capture_output: bool = False
) -> subprocess.CompletedProcess[str]:
    logger.debug("Running Docker command: %s", subprocess.list2cmdline(command))
    try:
        return subprocess.run(
            command,
            check=True,
            capture_output=capture_output,
            text=capture_output,
        )
    except FileNotFoundError as error:
        raise FilesystemExtractionError(
            "Docker CLI was not found. Install Docker Desktop and ensure 'docker' "
            "is available on PATH."
        ) from error
    except subprocess.CalledProcessError as error:
        details = error.stderr.strip() if error.stderr else ""
        message = (
            f"Docker command failed with exit code {error.returncode}: "
            f"{subprocess.list2cmdline(command)}"
        )
        if details:
            message = f"{message}. {details}"
        raise FilesystemExtractionError(
            message,
            retry_safe=not any(part == "rm" for part in command),
        ) from error
