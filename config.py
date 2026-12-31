from pathlib import Path, PurePosixPath


RELEASE_NOTES_URL = (
    "https://developers.google.com/tag-platform/tag-manager/server-side/release-notes"
)
REQUEST_TIMEOUT_SECONDS = 30
DOCKER_IMAGES_DIR = Path(__file__).resolve().parent / "docker_images"
EXTRACTED_DIR = Path(__file__).resolve().parent / "extracted"
TEMP_DIR = Path(__file__).resolve().parent / "temp"
COMPARISON_OUTPUT_DIR = Path(__file__).resolve().parent / "output"
CVE_CHANGES_DIR = COMPARISON_OUTPUT_DIR / "cve_changes"
FORMATTED_DIR = Path(__file__).resolve().parent / "formatted"
CODE_DIFFS_DIR = COMPARISON_OUTPUT_DIR / "code_diffs"
EXCLUDED_DIRECTORIES = ["node_modules"]
JAVASCRIPT_EXTENSIONS = frozenset({".js", ".mjs", ".cjs", ".jsx"})
CODE_COMPARISON_EXTENSIONS = JAVASCRIPT_EXTENSIONS | {".json"}
COMPARISON_REPORTS_DIR = COMPARISON_OUTPUT_DIR / "directory_comparisons"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
DOCUMENT_TEMPLATE_PATH = TEMPLATES_DIR / "Documentation Skeleton.docx"
DOCUMENT_REVISION = "1.0"
DOCKER_PATH = Path(r"C:\Program Files\Docker\Docker\resources\com.docker.backend.exe")


def is_excluded_directory_path(relative_path: str) -> bool:
    """Return whether a file path is beneath a configured excluded directory."""
    path_parts = tuple(
        part.casefold()
        for part in PurePosixPath(relative_path.replace("\\", "/")).parts
    )[:-1]
    for excluded_directory in EXCLUDED_DIRECTORIES:
        excluded_parts = tuple(
            part.casefold()
            for part in PurePosixPath(excluded_directory.replace("\\", "/")).parts
        )
        if not excluded_parts:
            continue
        if len(excluded_parts) == 1:
            if excluded_parts[0] in path_parts:
                return True
        elif any(
            path_parts[index : index + len(excluded_parts)] == excluded_parts
            for index in range(len(path_parts) - len(excluded_parts) + 1)
        ):
            return True
    return False
