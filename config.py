from pathlib import Path


RELEASE_NOTES_URL = (
    "https://developers.google.com/tag-platform/tag-manager/server-side/release-notes"
)
REQUEST_TIMEOUT_SECONDS = 30
DOCKER_IMAGES_DIR = Path(__file__).resolve().parent / "docker_images"
EXTRACTED_DIR = Path(__file__).resolve().parent / "extracted"
TEMP_DIR = Path(__file__).resolve().parent / "temp"
COMPARISON_OUTPUT_DIR = Path(__file__).resolve().parent / "output"
FORMATTED_DIR = Path(__file__).resolve().parent / "formatted"
CODE_DIFFS_DIR = COMPARISON_OUTPUT_DIR / "code_diffs"
CODE_DIFF_EXCLUDED_DIRECTORIES = ["node_modules"]
JAVASCRIPT_EXTENSIONS = frozenset({".js", ".mjs", ".cjs", ".jsx"})
COMPARISON_REPORTS_DIR = COMPARISON_OUTPUT_DIR / "directory_comparisons"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
DOCUMENT_TEMPLATE_PATH = TEMPLATES_DIR / "Documentation Skeleton.docx"
DOCUMENT_REVISION = "1.0"
DOCKER_PATH = Path(r"C:\Program Files\Docker\Docker\resources\com.docker.backend.exe")
