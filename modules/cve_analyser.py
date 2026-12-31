#cve_analyser.py
import json
import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from config import CVE_CHANGES_DIR
from modules.release_notes import Release

logger = logging.getLogger(__name__)

_CVE_ID_PATTERN = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)
_CVE_TITLE_PATTERN = re.compile(
    r"\bCVE-\d{4}-\d{4,}\s*\[([^\]\r\n]+)\]", re.IGNORECASE
)


class CVEAnalysisError(Exception):
    """Raised when Docker Scout CVE analysis cannot be completed."""


@dataclass(frozen=True)
class CVEFinding:
    cve_id: str
    package_identity: str | None
    message: str | None = None
    level: str | None = None
    kind: str | None = None
    locations: tuple[str, ...] = ()
    package_name: str | None = None
    installed_version: str | None = None
    fixed_version: str | None = None
    severity: str | None = None
    vulnerability_title: str | None = None
    affected_version: str | None = None
    cvss_score: int | float | None = None
    cvss_vector: str | None = None
    reference_url: str | None = None

    @property
    def unresolved(self) -> bool:
        return self.package_identity is None

    def as_dict(self) -> dict[str, Any]:
        finding: dict[str, Any] = {
            "cve_id": self.cve_id,
            "package_identity": self.package_identity,
            "package_name": self.package_name,
            "installed_version": self.installed_version,
            "fixed_version": self.fixed_version,
            "severity": self.severity,
            "vulnerability_title": self.vulnerability_title,
            "affected_version": self.affected_version,
            "cvss_score": self.cvss_score,
            "cvss_vector": self.cvss_vector,
            "reference_url": self.reference_url,
        }
        if self.unresolved:
            finding["unresolved"] = True
            if self.message is not None:
                finding["message"] = self.message
            if self.level is not None:
                finding["level"] = self.level
            if self.kind is not None:
                finding["kind"] = self.kind
            if self.locations:
                finding["locations"] = list(self.locations)
        return finding


@dataclass(frozen=True)
class CVEComparison:
    new_findings: tuple[CVEFinding, ...]
    fixed_findings: tuple[CVEFinding, ...]
    unchanged_findings: tuple[CVEFinding, ...]
    unresolved_previous_findings: tuple[CVEFinding, ...] = ()
    unresolved_latest_findings: tuple[CVEFinding, ...] = ()
    previous_findings: tuple[CVEFinding, ...] = ()
    latest_findings: tuple[CVEFinding, ...] = ()


def analyse_cve_changes(
    previous_release: Release,
    latest_release: Release,
    previous_archive_path: Path,
    latest_archive_path: Path,
    output_directory: Path = CVE_CHANGES_DIR,
) -> CVEComparison:
    """Scan existing archives, compare package-level CVEs, and save results."""
    if previous_release.version >= latest_release.version:
        raise CVEAnalysisError(
            "The previous SGTM release must be older than the latest release."
        )
    if previous_archive_path == latest_archive_path:
        raise CVEAnalysisError("The release archives must be different files.")

    for archive_path in (previous_archive_path, latest_archive_path):
        if not archive_path.is_file():
            raise CVEAnalysisError(
                f"Docker image archive does not exist: {archive_path}"
            )

    try:
        output_directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise CVEAnalysisError(
            f"Could not create CVE output directory {output_directory}: {error}"
        ) from error

    previous_sarif_path = output_directory / (
        f"cve_scan_previous_{previous_release.version}.sarif.json"
    )
    latest_sarif_path = output_directory / (
        f"cve_scan_latest_{latest_release.version}.sarif.json"
    )
    previous_findings = _scan_archive(previous_archive_path, previous_sarif_path)
    latest_findings = _scan_archive(latest_archive_path, latest_sarif_path)
    comparison = compare_findings(previous_findings, latest_findings)

    comparison_path = output_directory / "cve_comparison.json"
    _write_comparison(
        comparison_path,
        previous_release,
        latest_release,
        comparison,
    )
    logger.info("Saved CVE comparison to %s", comparison_path)
    return comparison


def compare_findings(
    previous_findings: Iterable[CVEFinding],
    latest_findings: Iterable[CVEFinding],
) -> CVEComparison:
    """Compare findings by CVE ID and affected package identity."""
    previous_items = tuple(previous_findings)
    latest_items = tuple(latest_findings)
    previous_resolved = {
        (finding.cve_id, finding.package_identity): finding
        for finding in previous_items
        if finding.package_identity is not None
    }
    latest_resolved = {
        (finding.cve_id, finding.package_identity): finding
        for finding in latest_items
        if finding.package_identity is not None
    }
    previous_unresolved = tuple(
        sorted(
            (
                finding
                for finding in previous_items
                if finding.unresolved
            ),
            key=_finding_sort_key,
        )
    )
    latest_unresolved = tuple(
        sorted(
            (
                finding
                for finding in latest_items
                if finding.unresolved
            ),
            key=_finding_sort_key,
        )
    )
    previous_all = tuple(sorted(previous_items, key=_finding_sort_key))
    latest_all = tuple(sorted(latest_items, key=_finding_sort_key))
    previous_keys = set(previous_resolved)
    latest_keys = set(latest_resolved)
    return CVEComparison(
        new_findings=tuple(
            latest_resolved[key]
            for key in sorted(latest_keys - previous_keys)
        ),
        fixed_findings=tuple(
            previous_resolved[key]
            for key in sorted(previous_keys - latest_keys)
        ),
        unchanged_findings=tuple(
            latest_resolved[key]
            for key in sorted(previous_keys & latest_keys)
        ),
        unresolved_previous_findings=previous_unresolved,
        unresolved_latest_findings=latest_unresolved,
        previous_findings=previous_all,
        latest_findings=latest_all,
    )


def parse_sarif(sarif: Mapping[str, Any]) -> set[CVEFinding]:
    """Extract CVE/package findings from Docker Scout SARIF results."""
    runs = sarif.get("runs")
    if not isinstance(runs, list):
        raise CVEAnalysisError("SARIF document must contain a runs array.")

    findings: set[CVEFinding] = set()
    for run_index, run_value in enumerate(runs):
        run = _require_mapping(run_value, f"SARIF run {run_index}")
        tool = _optional_mapping(run.get("tool"), f"SARIF run {run_index} tool")
        driver = _optional_mapping(tool.get("driver"), "SARIF tool driver")
        raw_rules = driver.get("rules", [])
        if not isinstance(raw_rules, list):
            raise CVEAnalysisError("SARIF driver rules must be an array.")

        rules = [
            _require_mapping(rule, f"SARIF rule {rule_index}")
            for rule_index, rule in enumerate(raw_rules)
        ]
        rules_by_id = {
            rule["id"]: rule
            for rule in rules
            if isinstance(rule.get("id"), str)
        }
        raw_results = run.get("results", [])
        if not isinstance(raw_results, list):
            raise CVEAnalysisError("SARIF run results must be an array.")

        for result_index, result_value in enumerate(raw_results):
            result = _require_mapping(
                result_value, f"SARIF result {result_index}"
            )
            rule = _rule_for_result(result, rules, rules_by_id)
            raw_cve_id = result.get("ruleId")
            if not isinstance(raw_cve_id, str) and rule is not None:
                raw_cve_id = rule.get("id")
            if not isinstance(raw_cve_id, str) or not _CVE_ID_PATTERN.fullmatch(
                raw_cve_id
            ):
                continue

            package_identities = _package_identities(result, rule)
            if package_identities:
                findings.update(
                    CVEFinding(
                        cve_id=raw_cve_id.upper(),
                        package_identity=package_identity,
                        package_name=_package_name(package_identity),
                        installed_version=_installed_version(package_identity),
                        **_finding_metadata(result, rule),
                    )
                    for package_identity in package_identities
                )
            else:
                findings.add(
                    CVEFinding(
                        cve_id=raw_cve_id.upper(),
                        package_identity=None,
                        **_finding_metadata(result, rule),
                        message=_result_message(result),
                        level=_optional_string(result.get("level")),
                        kind=_optional_string(result.get("kind")),
                        locations=_result_locations(result),
                    )
                )
    return findings


def _scan_archive(archive_path: Path, sarif_path: Path) -> set[CVEFinding]:
    command = [
        "docker",
        "scout",
        "cves",
        "--format",
        "sarif",
        "--output",
        str(sarif_path),
        f"archive://{archive_path}",
    ]
    logger.info("Scanning Docker archive for CVEs: %s", archive_path)
    logger.debug("Running Docker Scout command: %s", subprocess.list2cmdline(command))
    try:
        subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            errors="replace",
        )
    except FileNotFoundError as error:
        raise CVEAnalysisError(
            "Docker CLI was not found. Install Docker Desktop and ensure 'docker' "
            "with the Scout plugin is available on PATH."
        ) from error
    except OSError as error:
        raise CVEAnalysisError(
            f"Could not run Docker Scout CVE scan: {error}"
        ) from error
    except subprocess.CalledProcessError as error:
        details = (error.stderr or error.stdout or "").strip()
        raise CVEAnalysisError(
            "Docker Scout CVE scan failed with exit code "
            f"{error.returncode}{': ' + details if details else '.'}"
        ) from error

    try:
        sarif_data = json.loads(sarif_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CVEAnalysisError(
            f"Could not read Docker Scout SARIF output {sarif_path}: {error}"
        ) from error
    if not isinstance(sarif_data, dict):
        raise CVEAnalysisError(
            f"Docker Scout SARIF output is not a JSON object: {sarif_path}"
        )
    return parse_sarif(sarif_data)


def _rule_for_result(
    result: Mapping[str, Any],
    rules: list[dict[str, Any]],
    rules_by_id: Mapping[str, dict[str, Any]],
) -> dict[str, Any] | None:
    rule_id = result.get("ruleId")
    if isinstance(rule_id, str) and rule_id in rules_by_id:
        return rules_by_id[rule_id]
    rule_index = result.get("ruleIndex")
    if isinstance(rule_index, int) and not isinstance(rule_index, bool):
        if 0 <= rule_index < len(rules):
            return rules[rule_index]
    return None


def _package_identities(
    result: Mapping[str, Any], rule: Mapping[str, Any] | None
) -> tuple[str, ...]:
    identities: list[str] = []
    property_sources = [result.get("properties")]
    if rule is not None:
        property_sources.append(rule.get("properties"))
    for source in property_sources:
        if not isinstance(source, dict):
            continue
        raw_purls = source.get("purls")
        if isinstance(raw_purls, list):
            identities.extend(
                purl.strip()
                for purl in raw_purls
                if isinstance(purl, str) and purl.strip()
            )
        for key in ("purl", "packageUrl", "package_url"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                identities.append(value.strip())
        package = source.get("package")
        if isinstance(package, dict):
            purl = package.get("purl") or package.get("packageUrl")
            if isinstance(purl, str) and purl.strip():
                identities.append(purl.strip())
            name = package.get("name")
            version = package.get("version")
            identity = _name_version_identity(name, version)
            if identity is not None:
                identities.append(identity)
        identity = _name_version_identity(
            source.get("packageName") or source.get("name"),
            source.get("packageVersion") or source.get("version"),
        )
        if identity is not None:
            identities.append(identity)
    return tuple(dict.fromkeys(identities))


def _package_name(package_identity: str) -> str | None:
    coordinates = _package_coordinates(package_identity)
    if coordinates is None:
        return None
    return coordinates[0]


def _installed_version(package_identity: str) -> str | None:
    coordinates = _package_coordinates(package_identity)
    if coordinates is None:
        return None
    return coordinates[1]


def _package_coordinates(package_identity: str) -> tuple[str, str | None] | None:
    identity = package_identity.strip()
    if not identity:
        return None
    if identity.startswith("pkg:"):
        identity = identity[len("pkg:") :]
        identity = identity.split("#", maxsplit=1)[0]
        identity = identity.split("?", maxsplit=1)[0]
        if "/" not in identity:
            return None
        _, coordinates = identity.split("/", maxsplit=1)
    else:
        coordinates = identity

    name_and_version = coordinates.rsplit("/", maxsplit=1)[-1]
    name, separator, version = name_and_version.rpartition("@")
    if not separator:
        name, version = name_and_version, ""
    package_name = unquote(name).strip()
    if not package_name:
        return None
    installed_version = unquote(version).strip() if version else None
    return package_name, installed_version or None


def _fixed_version(
    result: Mapping[str, Any], rule: Mapping[str, Any] | None
) -> str | None:
    property_sources = [result.get("properties")]
    if rule is not None:
        property_sources.append(rule.get("properties"))
    for source in property_sources:
        if isinstance(source, dict):
            fixed_version = _optional_string(source.get("fixed_version"))
            if fixed_version is not None:
                return fixed_version
    return None


def _finding_metadata(
    result: Mapping[str, Any], rule: Mapping[str, Any] | None
) -> dict[str, Any]:
    properties = _rule_properties(rule)
    if properties is None:
        properties = {}

    raw_score = properties.get("cvssV3")
    cvss_score = (
        raw_score
        if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool)
        else None
    )
    return {
        "fixed_version": _fixed_version(result, rule),
        "severity": _optional_string(properties.get("cvssV3_severity")),
        "vulnerability_title": _rule_title(rule, result),
        "affected_version": _optional_string(properties.get("affected_version")),
        "cvss_score": cvss_score,
        "cvss_vector": _optional_string(properties.get("cvssV3_vector")),
        "reference_url": (
            _optional_string(rule.get("helpUri")) if rule is not None else None
        ),
    }


def _rule_properties(rule: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if rule is None:
        return None
    properties = rule.get("properties")
    return properties if isinstance(properties, dict) else None


def _rule_title(
    rule: Mapping[str, Any] | None,
    result: Mapping[str, Any] | None = None,
) -> str | None:
    """Extract a concise vulnerability title without using the full description."""
    if rule is None:
        return None

    rule_id = _optional_string(rule.get("id"))
    properties = _rule_properties(rule) or {}
    result_properties = (
        result.get("properties")
        if isinstance(result, Mapping) and isinstance(result.get("properties"), dict)
        else {}
    )

    # Prefer fields that explicitly identify themselves as a title.
    explicit_title_values = (
        rule.get("vulnerability_title"),
        rule.get("vulnerabilityTitle"),
        rule.get("title"),
        properties.get("vulnerability_title"),
        properties.get("vulnerabilityTitle"),
        properties.get("title"),
        result_properties.get("vulnerability_title"),
        result_properties.get("vulnerabilityTitle"),
        result_properties.get("title"),
    )
    for value in explicit_title_values:
        title = _normalise_title_value(value, rule_id)
        if title is not None:
            return title

    short_description = rule.get("shortDescription")
    if isinstance(short_description, dict):
        title = _normalise_title_value(short_description.get("text"), rule_id)
        if title is not None:
            return title

    # Docker Scout may include the CVE and bracketed title in a text field.
    # Extract only the bracketed title; never use the whole help/description text.
    text_candidates: list[Any] = []
    for description_key in ("help", "fullDescription"):
        description = rule.get(description_key)
        if isinstance(description, dict):
            text_candidates.extend((description.get("text"), description.get("markdown")))

    if isinstance(result, Mapping):
        message = result.get("message")
        if isinstance(message, dict):
            text_candidates.append(message.get("text"))
        elif isinstance(message, str):
            text_candidates.append(message)

    for value in text_candidates:
        if not isinstance(value, str) or not value.strip():
            continue
        match = _CVE_TITLE_PATTERN.search(value)
        if match:
            title = match.group(1).strip()
            if title:
                return title

    return None


def _normalise_title_value(value: Any, rule_id: str | None) -> str | None:
    """Return a title value, excluding a bare CVE ID or CVE-ID prefix."""
    title = _optional_string(value)
    if title is None:
        return None

    bracketed_match = _CVE_TITLE_PATTERN.search(title)
    if bracketed_match:
        extracted_title = bracketed_match.group(1).strip()
        return extracted_title or None

    if title.startswith("[") and title.endswith("]"):
        title = title[1:-1].strip()

    if rule_id is not None:
        if title.casefold() == rule_id.casefold():
            return None
        prefix = f"{rule_id}:"
        if title.casefold().startswith(prefix.casefold()):
            title = title[len(prefix):].strip()
            if not title:
                return None

    return title or None


def _result_message(result: Mapping[str, Any]) -> str | None:
    message = result.get("message")
    if isinstance(message, dict):
        return _optional_string(message.get("text"))
    return _optional_string(message)


def _result_locations(result: Mapping[str, Any]) -> tuple[str, ...]:
    raw_locations = result.get("locations")
    if not isinstance(raw_locations, list):
        return ()

    locations: list[str] = []
    for location in raw_locations:
        if not isinstance(location, dict):
            continue
        physical = location.get("physicalLocation")
        if not isinstance(physical, dict):
            continue
        artifact = physical.get("artifactLocation")
        if not isinstance(artifact, dict):
            continue
        uri = artifact.get("uri")
        if isinstance(uri, str) and uri.strip():
            locations.append(uri.strip())
    return tuple(dict.fromkeys(locations))


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _finding_sort_key(
    finding: CVEFinding,
) -> tuple[str, str, str, str, tuple[str, ...]]:
    return (
        finding.cve_id,
        finding.package_identity or "",
        finding.level or "",
        finding.message or "",
        finding.locations,
    )


def _name_version_identity(name: Any, version: Any) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    if isinstance(version, str) and version.strip():
        return f"{name.strip()}@{version.strip()}"
    return name.strip()


def _require_mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CVEAnalysisError(f"{label} must be a JSON object.")
    return value


def _optional_mapping(value: Any, label: str) -> dict[str, Any]:
    if value is None:
        return {}
    return _require_mapping(value, label)


def _write_comparison(
    output_path: Path,
    previous_release: Release,
    latest_release: Release,
    comparison: CVEComparison,
) -> None:
    payload = {
        "previous_version": str(previous_release.version),
        "latest_version": str(latest_release.version),
        "previous_digest": previous_release.digest,
        "latest_digest": latest_release.digest,
        "previous_findings": [
            finding.as_dict() for finding in comparison.previous_findings
        ],
        "latest_findings": [
            finding.as_dict() for finding in comparison.latest_findings
        ],
        "new": [finding.as_dict() for finding in comparison.new_findings],
        "fixed": [finding.as_dict() for finding in comparison.fixed_findings],
        "unchanged": [
            finding.as_dict() for finding in comparison.unchanged_findings
        ],
        "unresolved": {
            "previous": [
                finding.as_dict()
                for finding in comparison.unresolved_previous_findings
            ],
            "latest": [
                finding.as_dict()
                for finding in comparison.unresolved_latest_findings
            ],
        },
    }
    temporary_path: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".cve-comparison-",
            suffix=".tmp",
            dir=output_path.parent,
        )
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        temporary_path.write_text(
            json.dumps(payload, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary_path, output_path)
    except OSError as error:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise CVEAnalysisError(
            f"Could not save CVE comparison to {output_path}: {error}"
        ) from error
