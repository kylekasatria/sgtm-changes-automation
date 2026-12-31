import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path

from config import DOCKER_IMAGES_DIR, DOCKER_PATH
from modules.release_notes import Release

logger = logging.getLogger(__name__)

DOCKER_STARTUP_TIMEOUT_SECONDS = 120
DOCKER_POLL_INTERVAL_SECONDS = 5
DOCKER_SHUTDOWN_TIMEOUT_SECONDS = 30
_docker_desktop_started_by_script = False


class DockerManagerError(Exception):
    """Raised when a Docker image cannot be pulled or saved."""


def ensure_docker_running() -> None:
    """Start Docker Desktop if needed and wait for Docker Engine readiness."""
    global _docker_desktop_started_by_script

    def docker_info_succeeds(timeout: float) -> bool:
        try:
            result = subprocess.run(
                ["docker", "info"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    if docker_info_succeeds(timeout=10):
        logger.info("Docker Engine is ready.")
        return

    logger.debug("Docker Engine is unavailable; launching Docker Desktop.")
    if not DOCKER_PATH.is_file():
        raise DockerManagerError(
            f"Docker Desktop was not found at {DOCKER_PATH}."
        )

    try:
        subprocess.Popen(
            [str(DOCKER_PATH), "-with-frontend=false"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError as error:
        raise DockerManagerError(
            f"Could not launch Docker Desktop at {DOCKER_PATH}: {error}"
        ) from error

    _docker_desktop_started_by_script = True
    logger.debug("Docker Desktop launched; waiting for Docker Engine.")
    deadline = time.monotonic() + DOCKER_STARTUP_TIMEOUT_SECONDS
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if docker_info_succeeds(timeout=min(10, remaining)):
            logger.info("Docker Engine is ready.")
            return

        logger.debug(
            "Docker Engine is still starting; retrying in %d seconds.",
            DOCKER_POLL_INTERVAL_SECONDS,
        )
        time.sleep(min(DOCKER_POLL_INTERVAL_SECONDS, remaining))

    raise DockerManagerError(
        "Docker Engine did not become ready within "
        f"{DOCKER_STARTUP_TIMEOUT_SECONDS} seconds."
    )


def shutdown_docker_desktop() -> None:
    """Stop Docker Desktop only when this process started it."""
    global _docker_desktop_started_by_script
    if not _docker_desktop_started_by_script:
        logger.debug(
            "Docker Desktop was not started by this script; leaving it running."
        )
        return

    # Clear ownership before attempting shutdown so cleanup is not repeated.
    _docker_desktop_started_by_script = False
    try:
        result = subprocess.run(
            ["docker", "desktop", "stop"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=DOCKER_SHUTDOWN_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("Could not shut down Docker Desktop: %s", error)
        return

    if result.returncode != 0:
        details = (result.stderr or result.stdout or "").strip()
        logger.warning(
            "Docker Desktop shutdown command failed with exit code %d%s",
            result.returncode,
            f": {details}" if details else ".",
        )
        return

    logger.info("Shut Down Docker Desktop.")


def download_and_save_images(
    releases: list[Release], output_directory: Path = DOCKER_IMAGES_DIR
) -> list[Path]:
    """Pull digest-pinned images and atomically replace their archive files."""
    if not releases:
        raise ValueError("At least one release is required")

    try:
        output_directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise DockerManagerError(
            f"Could not create archive directory {output_directory}: {error}"
        ) from error
    archive_paths = [
        get_image_archive_path(release, output_directory) for release in releases
    ]

    if len(set(archive_paths)) != len(archive_paths):
        raise DockerManagerError("The releases produce duplicate archive names.")

    for release in releases:
        logger.debug(
            "Downloading Docker image %s for SGTM %s",
            release.image_reference,
            release.version,
        )
        _run_docker(["docker", "pull", release.image_reference])

    for release, archive_path in zip(releases, archive_paths):
        temporary_archive = None
        try:
            file_descriptor, temporary_path = tempfile.mkstemp(
                prefix=f".{archive_path.name}.",
                suffix=".tmp",
                dir=output_directory,
            )
            os.close(file_descriptor)
            temporary_archive = Path(temporary_path)
            logger.debug(
                "Saving Docker image %s to %s",
                release.image_reference,
                archive_path,
            )
            _run_docker(
                [
                    "docker",
                    "save",
                    "--output",
                    str(temporary_archive),
                    release.image_reference,
                ]
            )
            os.replace(temporary_archive, archive_path)
        except (DockerManagerError, OSError) as error:
            try:
                if temporary_archive is not None:
                    temporary_archive.unlink(missing_ok=True)
            except OSError:
                logger.exception(
                    "Could not remove incomplete archive %s", temporary_archive
                )
            if isinstance(error, DockerManagerError):
                raise
            raise DockerManagerError(
                f"Could not save Docker image archive {archive_path}: {error}"
            ) from error

        logger.debug("Saved Docker image archive: %s", archive_path)

    return archive_paths


def get_image_archive_path(
    release: Release, output_directory: Path = DOCKER_IMAGES_DIR
) -> Path:
    """Resolve the existing TAR archive path for one SGTM release."""
    return output_directory / f"gtm-{release.version}.tar"


def _run_docker(command: list[str]) -> None:
    logger.debug("Running Docker command: %s", subprocess.list2cmdline(command))
    try:
        subprocess.run(command, check=True)
    except FileNotFoundError as error:
        raise DockerManagerError(
            "Docker CLI was not found. Install Docker Desktop and ensure 'docker' "
            "is available on PATH."
        ) from error
    except subprocess.CalledProcessError as error:
        raise DockerManagerError(
            f"Docker command failed with exit code {error.returncode}: "
            f"{subprocess.list2cmdline(command)}"
        ) from error