import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup
from packaging.version import InvalidVersion, Version

from config import RELEASE_NOTES_URL, REQUEST_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)

_SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


class ReleaseNotesError(Exception):
    """Raised when release information cannot be fetched or validated."""


@dataclass(frozen=True)
class Release:
    version: Version
    image_reference: str
    digest: str


def get_latest_releases(count: int = 2) -> list[Release]:
    """Return the newest releases listed on Google's official release page."""
    if count < 1:
        raise ValueError("count must be at least 1")

    releases = get_available_releases()
    if len(releases) < count:
        raise ReleaseNotesError(
            f"Expected at least {count} valid releases, found {len(releases)}."
        )
    return releases[:count]


def get_available_releases() -> list[Release]:
    """Return all valid releases listed on Google's official release page."""
    try:
        response = requests.get(
            RELEASE_NOTES_URL,
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers={"User-Agent": "SGTM-Version-Comparison/1.0"},
        )
        response.raise_for_status()
    except requests.RequestException as error:
        raise ReleaseNotesError(f"Could not retrieve release notes: {error}") from error

    releases = _parse_releases(response.text)
    releases.sort(key=lambda release: release.version, reverse=True)
    return releases


def _parse_releases(html: str) -> list[Release]:
    soup = BeautifulSoup(html, "html.parser")
    releases_by_version: dict[Version, Release] = {}

    for heading in soup.find_all("h2"):
        version_link = heading.find("a", href=True)
        if version_link is None:
            continue

        try:
            version = Version(version_link.get_text(strip=True))
        except InvalidVersion:
            continue

        href = version_link["href"]
        image_reference = _image_reference_from_url(href)
        if image_reference is None:
            logger.warning("Skipping %s: no valid SHA256 image link found", version)
            continue

        digest = image_reference.rsplit("@sha256:", maxsplit=1)[1]
        releases_by_version[version] = Release(
            version=version,
            image_reference=image_reference,
            digest=digest,
        )

    return list(releases_by_version.values())


def _image_reference_from_url(url: str) -> str | None:
    parsed_url = urlsplit(url)
    if parsed_url.scheme != "https" or not parsed_url.netloc:
        return None

    image_reference = f"{parsed_url.netloc}{parsed_url.path}"
    if "@sha256:" not in image_reference:
        return None

    repository, digest = image_reference.rsplit("@sha256:", maxsplit=1)
    if not repository or not _SHA256_PATTERN.fullmatch(digest):
        return None

    return image_reference