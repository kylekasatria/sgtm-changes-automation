# document_generator.py
import json
import logging
import os
import tempfile
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Emu, Inches, Pt, RGBColor
from docx.text.run import Run

from config import (
    CODE_COMPARISON_EXTENSIONS,
    DOCUMENT_REVISION,
    DOCUMENT_TEMPLATE_PATH,
    JAVASCRIPT_EXTENSIONS,
    is_excluded_directory_path,
)
from modules.code_comparator import (
    DiffRowChangeType,
    SideBySideDiffRow,
    UnifiedDiffParseError,
    parse_unified_diff,
)

logger = logging.getLogger(__name__)


class DocumentGenerationError(Exception):
    """Raised when the comparison document cannot be generated safely."""


def generate_comparison_document(
    comparison_report_path: Path,
    code_diff_directory: Path,
    previous_version: str,
    latest_version: str,
    output_path: Path,
    cve_comparison_path: Path,
    template_path: Path = DOCUMENT_TEMPLATE_PATH,
) -> Path:
    """Populate the documentation skeleton with verified comparison results."""
    if not template_path.is_file():
        raise DocumentGenerationError(
            f"Word template not found: {template_path}")
    if not comparison_report_path.is_file():
        raise DocumentGenerationError(
            f"Comparison JSON not found: {comparison_report_path}"
        )
    if not cve_comparison_path.is_file():
        raise DocumentGenerationError(
            f"CVE comparison JSON not found: {cve_comparison_path}"
        )
    if output_path.resolve() == template_path.resolve():
        raise DocumentGenerationError(
            "The output path must not overwrite the original Word template."
        )

    try:
        report_data = json.loads(
            comparison_report_path.read_text(encoding="utf-8"))
        _validate_report(report_data, previous_version, latest_version)
        cve_data = json.loads(cve_comparison_path.read_text(encoding="utf-8"))
        _validate_cve_report(cve_data, previous_version, latest_version)
        document = Document(template_path)
    except (OSError, json.JSONDecodeError, ValueError) as error:
        raise DocumentGenerationError(
            f"Could not load template or comparison data: {error}"
        ) from error

    content_heading = _find_heading(document, "Content")
    appendix_heading = _find_heading(document, "Appendix")
    if content_heading is None or appendix_heading is None:
        raise DocumentGenerationError(
            "The template must contain 'Content' and 'Appendix' headings."
        )

    _populate_cover_page(document, previous_version, latest_version)
    _update_revision_table(document, DOCUMENT_REVISION)
    diff_files = _read_diff_files(code_diff_directory)
    directory_groups = report_data["directories"]
    top_level_groups = _group_directories(directory_groups)
    changed_groups = {
        name: changes
        for name, changes in top_level_groups.items()
        if changes["added"] or changes["deleted"] or changes["modified"]
    }

    _add_before(
        document,
        appendix_heading,
        f"1.0 Server-side tagging release notes comparison",
        "Heading 2",
    )
    _add_before(
        document,
        appendix_heading,
        "https://developers.google.com/tag-platform/tag-manager/server-side/release-notes",
        "Normal",
    )
    _add_before(
        document,
        appendix_heading,
        f"Previous version: {previous_version}    Latest version: {latest_version}",
        "Normal",
    )

    comparison_heading = (
        f"1.1 Overall directory comparison between v{previous_version} "
        f"and v{latest_version}"
    )
    _add_before(document, appendix_heading, comparison_heading, "Heading 2")
    overview_rows = [
        [
            name,
            str(len(changes["added"])),
            str(len(changes["deleted"])),
            str(len(changes["modified"])),
            str(len(changes["unchanged"])),
        ]
        for name, changes in sorted(changed_groups.items(), key=_directory_order)
    ]
    _add_table_before(
        document,
        appendix_heading,
        ["Directory", "Added", "Deleted", "Modified", "Unchanged"],
        overview_rows,
    )

    code_comparisons = [
        (relative_path, diff_files[relative_path])
        for entry in sorted(changed_groups.items(), key=_directory_order)
        for relative_path in sorted(entry[1]["modified"])
        if Path(relative_path).suffix.lower() in CODE_COMPARISON_EXTENSIONS
        and relative_path in diff_files
    ]

    section_number = 2
    file_changes_section_number = None
    for top_level, group in sorted(changed_groups.items(), key=_directory_order):
        display_name = "root" if top_level == "." else top_level
        _add_before(
            document,
            appendix_heading,
            f"1.{section_number} {display_name} folder",
            "Heading 2",
        )
        section_number += 1

        changed_file_rows = [
            [status, relative_path]
            for status in ("added", "deleted", "modified")
            for relative_path in group[status]
        ]
        if changed_file_rows:
            _add_table_before(
                document,
                appendix_heading,
                ["Change", "File"],
                changed_file_rows,
                color_change_cells=True,
            )

        if top_level == "app":
            file_changes_section_number = section_number
            _add_code_file_changes(
                document,
                appendix_heading,
                file_changes_section_number,
                code_comparisons,
                previous_version,
                latest_version,
            )
            section_number += 1

    if file_changes_section_number is None:
        file_changes_section_number = section_number
        _add_code_file_changes(
            document,
            appendix_heading,
            file_changes_section_number,
            code_comparisons,
            previous_version,
            latest_version,
        )

    appendix_cursor = _add_after(
        document,
        appendix_heading,
        f"Complete per-file comparison: {_workspace_relative_path(comparison_report_path)}",
    )
    if diff_files:
        _add_after(
            document,
            appendix_cursor,
            f"Unified diff files: {_workspace_relative_path(code_diff_directory)}",
        )
    else:
        _add_after(document, appendix_cursor,
                   "No unified diff files were provided.")

    _add_before(document, appendix_heading, "2. CVE Changes", "Heading 2")
    _add_cve_scan_section(
        document,
        appendix_heading,
        f"2.1 Previous Version: {previous_version}",
        previous_version,
        cve_data.get("previous_digest"),
        cve_data["previous_findings"],
    )
    _add_cve_scan_section(
        document,
        appendix_heading,
        f"2.2 Latest Version: {latest_version}",
        latest_version,
        cve_data.get("latest_digest"),
        cve_data["latest_findings"],
    )

    _enable_toc_update(document)
    temporary_output = None
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        file_descriptor, temporary_path = tempfile.mkstemp(
            prefix=f".{output_path.stem}.",
            suffix=".tmp",
            dir=output_path.parent,
        )
        os.close(file_descriptor)
        temporary_output = Path(temporary_path)
        document.save(temporary_output)
        os.replace(temporary_output, output_path)
    except Exception as error:
        if temporary_output is not None:
            try:
                temporary_output.unlink(missing_ok=True)
            except OSError:
                logger.exception(
                    "Could not remove incomplete Word report %s", temporary_output
                )
        raise DocumentGenerationError(
            f"Could not generate Word report {output_path}: {error}"
        ) from error

    logger.debug("Generated Word comparison report: %s", output_path)
    return output_path


def _populate_cover_page(document, previous_version: str, latest_version: str) -> None:
    title_content = "SGTM-CHANGES"
    comparison_title = f"{previous_version} -> {latest_version}"
    abstract_content = f"Document contains the summary of changed files between SGTM v{previous_version} and v{latest_version}."
    title_shapes = 0
    abstract_shapes = 0

    for shape_content in document.part.element.iter(qn("w:txbxContent")):
        paragraphs = list(shape_content.iter(qn("w:p")))

        title_paragraph = next(
            (
                paragraph
                for paragraph in paragraphs
                if _xml_paragraph_text(paragraph) == "[Document title]"
            ),
            None,
        )
        subtitle_paragraph = next(
            (
                paragraph
                for paragraph in paragraphs
                if _xml_paragraph_text(paragraph) == "[Document subtitle]"
            ),
            None,
        )
        if title_paragraph is not None and subtitle_paragraph is not None:
            title_text = list(title_paragraph.iter(qn("w:t")))
            if not title_text:
                raise DocumentGenerationError(
                    "The cover title text box has no existing text run."
                )
            _replace_shape_paragraph_text(title_paragraph, title_content)
            title_run = title_text[0].getparent()
            line_break = OxmlElement("w:br")
            version_text = OxmlElement("w:t")
            version_text.text = comparison_title
            title_run.append(line_break)
            title_run.append(version_text)
            _replace_shape_paragraph_text(
                subtitle_paragraph, f"V{DOCUMENT_REVISION}"
            )
            _make_shape_text_static(title_paragraph)
            _make_shape_text_static(subtitle_paragraph)
            title_shapes += 1
            continue

        abstract_paragraph = next(
            (
                paragraph
                for paragraph in paragraphs
                if _xml_paragraph_text(paragraph).startswith(
                    "[Draw your reader in with an engaging abstract."
                )
            ),
            None,
        )
        if abstract_paragraph is None:
            continue
        _replace_shape_paragraph_text(abstract_paragraph, abstract_content)
        _make_shape_text_static(abstract_paragraph)
        abstract_shapes += 1

    if not title_shapes or not abstract_shapes:
        missing_fields = []
        if not title_shapes:
            missing_fields.append("title and subtitle")
        if not abstract_shapes:
            missing_fields.append("abstract")
        raise DocumentGenerationError(
            "Could not find the existing cover page text box(es) for "
            + " and ".join(missing_fields)
            + "."
        )


def _xml_paragraph_text(paragraph) -> str:
    return "".join(
        text_node.text or "" for text_node in paragraph.iter(qn("w:t"))
    )


def _replace_shape_paragraph_text(paragraph, value: str) -> None:
    text_nodes = list(paragraph.iter(qn("w:t")))
    if not text_nodes:
        raise DocumentGenerationError(
            "A cover page text box paragraph has no existing text run."
        )

    old_lengths = [len(text_node.text or "") for text_node in text_nodes]
    total_old_length = sum(old_lengths)
    remaining_weight = total_old_length
    offset = 0

    for index, text_node in enumerate(text_nodes):
        if index == len(text_nodes) - 1:
            text_node.text = value[offset:]
            continue

        weight = old_lengths[index]
        target_offset = (
            offset
            if remaining_weight == 0
            else offset + round(len(value) * weight / remaining_weight)
        )
        split_offset = _nearest_word_boundary(value, target_offset, offset)
        text_node.text = value[offset:split_offset]
        offset = split_offset
        remaining_weight -= weight


def _nearest_word_boundary(text: str, target: int, minimum: int) -> int:
    boundaries = [
        index + 1
        for index, character in enumerate(text)
        if character.isspace() and index + 1 >= minimum
    ]
    if not boundaries:
        return max(minimum, min(target, len(text)))
    return min(boundaries, key=lambda boundary: abs(boundary - target))


def _make_shape_text_static(paragraph) -> None:
    for content_control in paragraph.iter(qn("w:sdt")):
        properties = content_control.find(qn("w:sdtPr"))
        if properties is None:
            continue
        for property_name in ("w:showingPlcHdr", "w:dataBinding"):
            property_element = properties.find(qn(property_name))
            if property_element is not None:
                properties.remove(property_element)


def _validate_report(
    report_data: Any, previous_version: str, latest_version: str
) -> None:
    if not isinstance(report_data, dict) or not isinstance(
        report_data.get("directories"), dict
    ):
        raise ValueError("Comparison JSON must contain a directories object.")
    if report_data.get("previous_version") != previous_version:
        raise ValueError("Comparison JSON has a different previous version.")
    if report_data.get("latest_version") != latest_version:
        raise ValueError("Comparison JSON has a different latest version.")

    for directory, changes in report_data["directories"].items():
        if not isinstance(directory, str) or not isinstance(changes, dict):
            raise ValueError(
                "Comparison JSON contains an invalid directory entry.")
        for status in ("added", "deleted", "modified", "unchanged"):
            if not isinstance(changes.get(status), list) or not all(
                isinstance(path, str) for path in changes[status]
            ):
                raise ValueError(
                    f"Directory {directory!r} has an invalid {status!r} list."
                )


def _validate_cve_report(
    report_data: Any, previous_version: str, latest_version: str
) -> None:
    if not isinstance(report_data, dict):
        raise ValueError("CVE comparison JSON must be an object.")
    if report_data.get("previous_version") != previous_version:
        raise ValueError("CVE comparison JSON has a different previous version.")
    if report_data.get("latest_version") != latest_version:
        raise ValueError("CVE comparison JSON has a different latest version.")
    for key in ("previous_findings", "latest_findings"):
        findings = report_data.get(key)
        if not isinstance(findings, list):
            raise ValueError(f"CVE comparison JSON must contain a {key} array.")
        for finding in findings:
            if not isinstance(finding, dict) or not isinstance(
                finding.get("cve_id"), str
            ):
                raise ValueError(f"CVE comparison JSON contains an invalid {key} entry.")
            for field in (
                "package_name",
                "installed_version",
                "fixed_version",
                "severity",
                "vulnerability_title",
                "affected_version",
                "cvss_vector",
                "reference_url",
            ):
                value = finding.get(field)
                if value is not None and not isinstance(value, str):
                    raise ValueError(
                        f"CVE comparison JSON contains an invalid {field!r}."
                    )
            cvss_score = finding.get("cvss_score")
            if cvss_score is not None and (
                not isinstance(cvss_score, (int, float))
                or isinstance(cvss_score, bool)
            ):
                raise ValueError("CVE comparison JSON contains an invalid 'cvss_score'.")


def _find_heading(document, text: str):
    for paragraph in document.paragraphs:
        if paragraph.text.strip() == text and paragraph.style.name.startswith("Heading"):
            return paragraph
    return None


def _update_revision_table(document, revision: str) -> None:
    for table in document.tables:
        if not table.rows or len(table.rows[0].cells) < 3:
            continue
        headers = [cell.text.strip().casefold()
                   for cell in table.rows[0].cells[:3]]
        if headers != ["rev", "pic", "date"]:
            continue

        for row in table.rows[1:]:
            if not any(cell.text.strip() for cell in row.cells[:3]):
                row.cells[0].text = revision
                row.cells[1].text = "Automated"
                row.cells[2].text = date.today().strftime("%d %B %Y")
                return


def _group_directories(directories: dict[str, dict[str, list[str]]]):
    groups = defaultdict(lambda: {key: [] for key in (
        "added", "deleted", "modified", "unchanged")})
    for directory, changes in directories.items():
        top_level = directory.split(
            "/", maxsplit=1)[0] if directory != "." else "."
        for status in groups[top_level]:
            groups[top_level][status].extend(
                path
                for path in changes[status]
                if not is_excluded_directory_path(path)
            )
    return groups


def _directory_order(item):
    preferred_order = {"var": 0, "etc": 1, "nodejs": 2, "usr": 3, "app": 4}
    name = item[0]
    return preferred_order.get(name, 5), name


def _read_diff_files(code_diff_directory: Path):
    diff_files = {}
    if not code_diff_directory.is_dir():
        return diff_files

    moved_line_metadata = {}
    metadata_path = code_diff_directory / ".moved_lines.json"
    if metadata_path.is_file():
        try:
            moved_line_metadata = json.loads(
                metadata_path.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as error:
            raise DocumentGenerationError(
                f"Could not read moved-line metadata {metadata_path}: {error}"
            ) from error
        if not isinstance(moved_line_metadata, dict):
            raise DocumentGenerationError(
                f"Moved-line metadata must be an object: {metadata_path}"
            )

    for diff_path in sorted(code_diff_directory.rglob("*.diff")):
        relative_path = diff_path.relative_to(
            code_diff_directory).as_posix()[:-5]
        if is_excluded_directory_path(relative_path):
            continue
        try:
            rows = parse_unified_diff(diff_path)
        except (OSError, UnifiedDiffParseError) as error:
            raise DocumentGenerationError(
                f"Could not read unified diff {diff_path}: {error}"
            ) from error
        added_lines = sum(
            row.change_type in {DiffRowChangeType.ADDED,
                                DiffRowChangeType.MODIFIED}
            for row in rows
        )
        removed_lines = sum(
            row.change_type in {DiffRowChangeType.DELETED,
                                DiffRowChangeType.MODIFIED}
            for row in rows
        )
        moved_lines = moved_line_metadata.get(relative_path, {})
        if not isinstance(moved_lines, dict):
            raise DocumentGenerationError(
                f"Invalid moved-line metadata for {relative_path!r}."
            )
        previous_moved_lines = moved_lines.get("previous", [])
        latest_moved_lines = moved_lines.get("latest", [])
        if not isinstance(previous_moved_lines, list) or not isinstance(
            latest_moved_lines, list
        ):
            raise DocumentGenerationError(
                f"Invalid moved-line lists for {relative_path!r}."
            )
        if any(
            not isinstance(line, int) or isinstance(line, bool) or line < 1
            for line in (*previous_moved_lines, *latest_moved_lines)
        ):
            raise DocumentGenerationError(
                f"Invalid moved-line numbers for {relative_path!r}."
            )
        diff_files[relative_path] = (
            diff_path,
            added_lines,
            removed_lines,
            rows,
            frozenset(previous_moved_lines),
            frozenset(latest_moved_lines),
        )
    return diff_files


def _add_code_file_changes(
    document,
    reference_paragraph,
    section_number: int,
    code_comparisons,
    previous_version: str,
    latest_version: str,
) -> None:
    _add_before(
        document,
        reference_paragraph,
        f"1.{section_number} File Changes",
        "Heading 2",
    )
    for file_index, (relative_path, diff_info) in enumerate(
        code_comparisons, start=1
    ):
        file_heading = f"1.{section_number}.{file_index} {relative_path}"
        code_heading = _add_before(
            document,
            reference_paragraph,
            file_heading,
            "Heading 3",
        )
        (
            diff_path,
            added_lines,
            removed_lines,
            code_rows,
            previous_moved_lines,
            latest_moved_lines,
        ) = diff_info
        artifact_path = _workspace_relative_path(diff_path)
        _add_before(
            document,
            reference_paragraph,
            (
                f"Unified diff: {artifact_path} "
                f"(+{added_lines}/-{removed_lines} lines)."
            ),
            "Normal",
        )
        if code_heading is not None and len(code_rows) > 50:
            code_heading.paragraph_format.page_break_before = True
        _add_side_by_side_code_table(
            document,
            reference_paragraph,
            code_rows,
            previous_version,
            latest_version,
            previous_moved_lines,
            latest_moved_lines,
        )

        _add_analysis_section(document, reference_paragraph)


def _add_analysis_section(document, reference_paragraph) -> None:
    _add_before(
        document,
        reference_paragraph,
        "Analysis",
        "Heading 4",
    )
    table = document.add_table(rows=1, cols=1)
    table.style = "Table Grid"
    row = table.rows[0]
    row.height = Inches(0.3)
    row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
    reference_paragraph._p.addprevious(table._tbl)
def _add_side_by_side_code_table(
    document,
    reference_paragraph,
    rows: tuple[SideBySideDiffRow, ...],
    previous_version: str,
    latest_version: str,
    previous_moved_lines: frozenset[int],
    latest_moved_lines: frozenset[int],
):
    table = document.add_table(rows=1, cols=2)
    table.style = "Table Grid"
    table.autofit = False
    available_width = (
        document.sections[0].page_width
        - document.sections[0].left_margin
        - document.sections[0].right_margin
    )
    column_width = Emu(available_width // 2)
    table.columns[0].width = column_width
    table.columns[1].width = column_width

    header = table.rows[0]
    _mark_repeating_header(header)
    for cell, label in zip(
        header.cells,
        (f"Previous ({previous_version})", f"Latest ({latest_version})"),
    ):
        cell.width = column_width
        cell.text = label
        _set_cell_shading(cell, "DCE4F8")
        for run in cell.paragraphs[0].runs:
            run.bold = True
            run.font.color.rgb = RGBColor(0, 0, 0)

    for diff_row in rows:
        word_row = table.add_row()
        _prevent_row_split(word_row)
        is_genuine_modification = (
            diff_row.change_type is DiffRowChangeType.MODIFIED
            and diff_row.previous_code.lstrip() != diff_row.latest_code.lstrip()
        )
        for cell, line_number, code, fill in (
            (
                word_row.cells[0],
                diff_row.previous_line_number,
                diff_row.previous_code,
                (
                    None
                    if (
                        diff_row.previous_line_number in previous_moved_lines
                        and not is_genuine_modification
                    )
                    else "FCE4D6"
                    if diff_row.change_type
                    in {DiffRowChangeType.DELETED, DiffRowChangeType.MODIFIED}
                    else None
                ),
            ),
            (
                word_row.cells[1],
                diff_row.latest_line_number,
                diff_row.latest_code,
                (
                    None
                    if (
                        diff_row.latest_line_number in latest_moved_lines
                        and not is_genuine_modification
                    )
                    else "E2F0D9"
                    if diff_row.change_type
                    in {DiffRowChangeType.ADDED, DiffRowChangeType.MODIFIED}
                    else None
                ),
            ),
        ):
            cell.width = column_width
            _set_code_cell_text(cell, line_number, code)
            if fill is not None:
                _set_cell_shading(cell, fill)

    reference_paragraph._p.addprevious(table._tbl)


def _set_code_cell_text(cell, line_number: int | None, code: str) -> None:
    paragraph = cell.paragraphs[0]
    paragraph.paragraph_format.keep_together = False
    if line_number is None:
        display_text = ""
    else:
        display_text = f"{line_number:>5}  {code}"
    run = paragraph.add_run(display_text)
    run.font.name = "Consolas"
    run.font.size = Pt(8)
    run._element.rPr.rFonts.set(qn("w:eastAsia"), "Consolas")


def _set_cell_shading(cell, fill: str) -> None:
    properties = cell._tc.get_or_add_tcPr()
    shading = properties.find(qn("w:shd"))
    if shading is None:
        shading = OxmlElement("w:shd")
        properties.append(shading)
    shading.set(qn("w:fill"), fill)


def _mark_repeating_header(row) -> None:
    row_properties = row._tr.get_or_add_trPr()
    repeating_header = OxmlElement("w:tblHeader")
    repeating_header.set(qn("w:val"), "true")
    row_properties.append(repeating_header)
    _prevent_row_split(row)


def _prevent_row_split(row) -> None:
    row_properties = row._tr.get_or_add_trPr()
    row_properties.append(OxmlElement("w:cantSplit"))


def _add_before(document, reference_paragraph, text: str, style: str):
    paragraph = document.add_paragraph(text, style=style)
    reference_paragraph._p.addprevious(paragraph._p)
    return paragraph


def _add_after(document, reference_paragraph, text: str):
    paragraph = document.add_paragraph(text, style="Normal")
    reference_paragraph._p.addnext(paragraph._p)
    return paragraph


def _add_table_before(document, reference_paragraph, headers, rows, color_change_cells: bool = False):
    table = document.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    for cell, header in zip(table.rows[0].cells, headers):
        cell.text = header
        _set_cell_shading(cell, "DCE4F8")
        for paragraph in cell.paragraphs:
            for run in paragraph.runs:
                run.bold = True
                run.font.color.rgb = RGBColor(0, 0, 0)

    change_colors = {
        "added": "E2F0D9",
        "deleted": "FCE4D6",
        "modified": "FFF2CC",
    }
    for row_values in rows:
        cells = table.add_row().cells
        for index, (cell, value) in enumerate(zip(cells, row_values)):
            cell.text = value
            _set_cell_shading(cell, "E7E6E6" if index == 0 else "FFFFFF")
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    run.bold = index == 0
                    run.font.color.rgb = RGBColor(0, 0, 0)
            if color_change_cells and index == 0:
                fill = change_colors.get(str(value).casefold())
                if fill:
                    _set_cell_shading(cell, fill)
    reference_paragraph._p.addprevious(table._tbl)


def _add_cve_scan_section(
    document,
    reference_paragraph,
    heading: str,
    image_version: str,
    image_digest: str | None,
    findings: list[dict[str, Any]],
) -> None:
    _add_before(document, reference_paragraph, heading, "Heading 3")
    severity_counts = {
        severity: sum(
            1
            for finding in findings
            if (finding.get("severity") or "").casefold() == severity.casefold()
        )
        for severity in ("Critical", "High", "Medium", "Low")
    }

    _add_before(document, reference_paragraph, "Scan Overview", "Heading 4")
    overview_rows = [
        ["Image version", image_version],
        ["Image digest", image_digest or "Not available"],
        ["Critical vulnerabilities", str(severity_counts["Critical"])],
        ["High vulnerabilities", str(severity_counts["High"])],
        ["Medium vulnerabilities", str(severity_counts["Medium"])],
        ["Low vulnerabilities", str(severity_counts["Low"])],
    ]
    _add_table_before(
        document,
        reference_paragraph,
        ["Overview", "Value"],
        overview_rows,
    )

    _add_before(document, reference_paragraph, "CVE Findings", "Heading 4")
    if not findings:
        _add_before(
            document,
            reference_paragraph,
            "No CVE findings detected.",
            "Normal",
        )
    else:
        package_groups: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
        for finding in findings:
            identity = finding.get("package_identity")
            package_groups[identity if isinstance(identity, str) else None].append(
                finding
            )
        for identity in sorted(package_groups, key=lambda value: value or ""):
            _add_cve_package_table(
                document,
                reference_paragraph,
                identity,
                package_groups[identity],
            )


def _add_cve_package_table(
    document,
    reference_paragraph,
    package_identity: str | None,
    findings: list[dict[str, Any]],
) -> None:
    section = document.sections[0]
    available_width = (
        section.page_width
        - section.left_margin
        - section.right_margin
    )

    label_width = Emu(int(available_width * 0.25))
    value_width = Emu(available_width - label_width)

    table = document.add_table(rows=0, cols=2)
    table.style = "Table Grid"
    table.autofit = False

    table.columns[0].width = label_width
    table.columns[1].width = value_width

    _set_cve_table_borders(table)

    first_finding = findings[0]
    package_name = first_finding.get("package_name")
    installed_version = first_finding.get("installed_version")
    package_header = (
        f"Package: {_display_cve_value(package_name)}"
        f" | Installed version: {_display_cve_value(installed_version)}"
        f" | PURL: {_display_cve_value(package_identity)}"
    )

    package_row = table.add_row()
    package_cell = package_row.cells[0].merge(package_row.cells[1])
    package_cell.text = package_header
    _format_cve_package_header(package_cell)

    for finding in sorted(findings, key=lambda item: item["cve_id"]):
        cve_row = table.add_row()
        cve_cell = cve_row.cells[0].merge(cve_row.cells[1])
        severity = finding.get("severity")
        cve_cell.text = (
            f"{finding['cve_id']}  |  Severity: "
            f"{_display_cve_value(severity)}"
        )
        _format_cve_finding_header(cve_cell)

        reference_url = finding.get("reference_url")
        detail_rows = (
            ("Vulnerability title", _bracket_title(finding.get("vulnerability_title"))),
            ("Installed version", _display_cve_value(finding.get("installed_version"))),
            ("Affected version range", _display_cve_value(finding.get("affected_version"))),
            ("Fixed version", _display_cve_value(finding.get("fixed_version"))),
            ("CVSS score", _display_optional_cve_metadata(finding.get("cvss_score"))),
            ("CVSS vector", _display_optional_cve_metadata(finding.get("cvss_vector"))),
            ("Docker Scout reference URL", _display_cve_value(reference_url)),
        )

        for label, value in detail_rows:
            row = table.add_row()
            label_cell, value_cell = row.cells
            label_cell.text = label

            if label == "Docker Scout reference URL" and _is_http_url(reference_url):
                _add_hyperlink(value_cell.paragraphs[0], value, reference_url)
            else:
                value_cell.text = value

            _format_cve_detail_row(label_cell, value_cell, label)

    for row in table.rows:
        if row.cells[0]._tc is row.cells[1]._tc:
            row.cells[0].width = Emu(available_width)
        else:
            row.cells[0].width = label_width
            row.cells[1].width = value_width

        for cell in row.cells:
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP

    reference_paragraph._p.addprevious(table._tbl)


def _bracket_title(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return "-"
    title = value.strip()
    if title == "-":
        return "-"
    if title.startswith("[") and title.endswith("]"):
        return title
    return f"[{title}]"


def _format_cve_package_header(cell) -> None:
    _set_cell_shading(cell, "DCE4F8")
    _set_cell_padding(cell)
    for paragraph in cell.paragraphs:
        for run in paragraph.runs:
            run.bold = True
            run.font.color.rgb = RGBColor(0, 0, 0)
            run.font.size = Pt(10)


def _format_cve_finding_header(cell) -> None:
    _set_cell_shading(cell, "DCE4F8")
    _set_cell_padding(cell)
    for paragraph in cell.paragraphs:
        for run in paragraph.runs:
            run.bold = True
            run.font.color.rgb = RGBColor(0, 0, 0)
            run.font.size = Pt(10)


def _format_cve_detail_row(label_cell, value_cell, label: str) -> None:
    _set_cell_shading(label_cell, "E7E6E6")
    _set_cell_shading(value_cell, "FFFFFF")

    _set_cell_padding(label_cell)
    _set_cell_padding(value_cell)

    for cell in (label_cell, value_cell):
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
        for paragraph in cell.paragraphs:
            paragraph.paragraph_format.keep_together = False
            for run in paragraph.runs:
                run.font.size = Pt(10)

    for run in label_cell.paragraphs[0].runs:
        run.bold = True

    if label == "Docker Scout reference URL":
        for paragraph in value_cell.paragraphs:
            for run in paragraph.runs:
                run.font.size = Pt(10)


def _set_cell_padding(cell) -> None:
    properties = cell._tc.get_or_add_tcPr()
    margins = properties.first_child_found_in("w:tcMar")
    if margins is None:
        margins = OxmlElement("w:tcMar")
        properties.append(margins)
    for side in ("top", "start", "bottom", "end"):
        margin = margins.find(qn(f"w:{side}"))
        if margin is None:
            margin = OxmlElement(f"w:{side}")
            margins.append(margin)
        margin.set(qn("w:w"), "80")
        margin.set(qn("w:type"), "dxa")


def _set_cve_table_borders(table) -> None:
    properties = table._tbl.tblPr
    borders = properties.first_child_found_in("w:tblBorders")
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        properties.append(borders)
    for edge in ("top", "start", "bottom", "end", "insideH", "insideV"):
        border = borders.find(qn(f"w:{edge}"))
        if border is None:
            border = OxmlElement(f"w:{edge}")
            borders.append(border)
        border.set(qn("w:val"), "single")
        border.set(qn("w:sz"), "4")
        border.set(qn("w:space"), "0")
        border.set(qn("w:color"), "000000")


def _display_cve_value(value: Any) -> str:
    if value is None or value == "":
        return "Not available"
    return str(value)


def _display_optional_cve_metadata(value: Any) -> str:
    """Display a dash for missing title/CVSS metadata without changing source data."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return "-"
    return str(value)


def _is_http_url(value: Any) -> bool:
    return isinstance(value, str) and value.strip().casefold().startswith(
        ("https://", "http://")
    )


def _add_hyperlink(paragraph, display_text: str, url: str) -> None:
    """Add a clickable external hyperlink with black, non-underlined text."""
    relationship_id = paragraph.part.relate_to(
        url,
        RELATIONSHIP_TYPE.HYPERLINK,
        is_external=True,
    )
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), relationship_id)
    hyperlink.set(qn("w:history"), "1")

    run_element = OxmlElement("w:r")
    hyperlink.append(run_element)
    paragraph._p.append(hyperlink)

    hyperlink_run = Run(run_element, paragraph)
    hyperlink_run.text = display_text
    hyperlink_run.font.size = Pt(10)
    hyperlink_run.font.color.rgb = RGBColor(0, 0, 0)
    hyperlink_run.font.underline = False


def _enable_toc_update(document) -> None:
    settings = document.settings._element
    update_fields = settings.find(qn("w:updateFields"))
    if update_fields is None:
        update_fields = OxmlElement("w:updateFields")
        settings.append(update_fields)
    update_fields.set(qn("w:val"), "true")


def _workspace_relative_path(path: Path) -> str:
    workspace_root = Path(__file__).resolve().parents[1]
    try:
        return path.resolve().relative_to(workspace_root).as_posix()
    except ValueError:
        return path.as_posix()
