# SGTM Changes Automation

## 1. Project Overview

This project automates the comparison of two Google Tag Manager Server-Side Tagging (SGTM) Docker image versions.

Previously, the comparison process involved manually downloading Docker images, extracting their filesystems, comparing files using WinMerge, and documenting the changes.

This automation combines these steps into a Python program and generates a Word report containing the comparison results.

## 2. Program Workflow

The program consists of seven phases:

| Phase | Description |
|---|---|
| Phase 1: Retrieve Release Information | Retrieves SGTM versions and their SHA256 digests from Google's official release notes. By default, the latest two releases are selected. Manual version selection is also available. |
| Phase 2: Download Docker Images | Downloads both Docker images and saves them as TAR files. |
| Phase 3: Extract Docker Filesystems | Creates temporary containers and exports their filesystems without starting the SGTM application. |
| Phase 4: Compare Filesystems | Identifies added, deleted, modified, and unchanged files. Results are saved in JSON format. |
| Phase 5: Format Modified Code Files | Copies modified JavaScript and JSON files and formats the copies using Prettier. |
| Phase 6: Compare Formatted Code | Compares formatted JavaScript and JSON files, detects moved JSON lines, and generates `.diff` files with movement metadata. |
| Phase 7: Generate Word Report | Generates a Word report containing filesystem changes and detailed JavaScript and JSON comparisons. |

### JSON Moved-Line Detection

For JSON comparisons, Git diff is used to identify potential moved lines. Additional JSON-aware validation checks the parent path, property name, and value to ensure that a property is only considered moved when it remains under the same parent with the same value.

This prevents properties moved between different parent objects or properties with modified values from being incorrectly classified as harmless movements.

JavaScript comparison continues to use Python's `difflib`.

## 3. Technologies Used

| Technology | Purpose |
|---|---|
| Python | Main programming language used to coordinate the automation. |
| Docker | Downloads images and exports their filesystems. |
| Requests | Retrieves Google's release notes webpage. |
| BeautifulSoup | Extracts version information and SHA256 digests from the webpage. |
| Packaging | Compares and sorts software version numbers. |
| Prettier | Formats JavaScript and JSON files before comparison. |
| difflib | Identifies differences between JavaScript code. |
| Git diff | Compares JSON files and identifies potential moved lines. |
| JSON | Stores filesystem comparison results and moved-line metadata. |
| python-docx | Creates and edits the Word report. |

## 4. Project Structure

```text
sgtm-changes-automation/
├── modules/
├── templates/
├── tests/
├── .gitignore
├── config.py
├── main.py
├── package.json
├── package-lock.json
├── requirements.txt
└── README.md
```

## 5. Requirements

Before running the program, ensure the following are installed:

- Python
- Docker Desktop
- Node.js and npm
- Git (required for JSON moved-line comparison)

## 6. Installation

**Step 1: Clone the repository**

```bash
git clone https://github.com/YOUR_USERNAME/sgtm-changes-automation.git
```

**Step 2: Navigate to the project directory**

```bash
cd sgtm-changes-automation
```

**Step 3: Create a Python virtual environment**

```bash
python -m venv .venv
```

**Step 4: Activate the virtual environment**

Windows:

```bash
.venv\Scripts\activate
```

**Step 5: Install Python dependencies**

```bash
pip install -r requirements.txt
```

**Step 6: Install Node.js dependencies**

```bash
npm install
```

## 7. Running the Program

### Run the complete automation

To automatically compare the latest two SGTM releases, run:

```bash
python main.py
```

This is the default behaviour. The program retrieves the latest two releases and proceeds through all seven phases without asking for manual version selection.

### Manually select versions

To choose which two SGTM versions to compare, run:

```bash
python main.py --select-versions
```

The program will:

1. Retrieve all available SGTM releases.
2. Display the available versions.
3. Prompt you to select the older version.
4. Prompt you to select the newer version.
5. Validate that the selected versions are different and that the older version is lower than the newer version.
6. Ask for confirmation before proceeding.
7. Execute all seven phases using the selected versions.

### Run individual phases

Individual phases can also be executed using the available command-line options:

| Command | Description |
|---|---|
| `python main.py --get-release-info` | Runs Phase 1 and retrieves the latest two releases. |
| `python main.py --download-images` | Runs Phase 2. |
| `python main.py --extract-filesystems` | Runs Phase 3. |
| `python main.py --compare-filesystems` | Runs Phase 4. |
| `python main.py --format-changed-js` | Runs Phase 5. |
| `python main.py --compare-code` | Runs Phase 6. |
| `python main.py --generate-document` | Runs Phase 7. |

**Note:** Individual phases require their necessary input files from earlier phases. Running an individual phase does not automatically execute its prerequisite phases.

## 8. Generated Outputs

The program generates the following outputs during execution:

| Output | Description |
|---|---|
| `docker_images/` | Downloaded Docker image TAR files and release information. |
| `extracted/` | Extracted filesystems from both Docker images. |
| `formatted/` | Formatted copies of modified JavaScript and JSON files. |
| `output/directory_comparisons/` | JSON filesystem comparison results. |
| `output/code_diffs/` | Generated code difference files and JSON moved-line metadata. |
| `output/` | Generated Word comparison report. |

Generated folders are excluded from Git because they can be recreated by running the automation.

## 9. Important Considerations

- **Version Selection:** By default, the program compares the latest two SGTM releases. The `--select-versions` option allows manual selection of two available releases.
- **Exact Version Identification:** SHA256 digests identify the exact Docker images being compared.
- **No Application Startup:** Temporary containers are created only to export their filesystems. The SGTM application itself is not started.
- **Preserving Original Files:** Original extracted JavaScript and JSON files remain unchanged during formatting. Prettier operates on separate copies.
- **JSON Moved-Line Detection:** Git diff identifies potential moved lines, while JSON-aware validation checks the parent path, property name, and value before classifying them as harmless movements.
- **JavaScript Comparison:** JavaScript files continue to use Python's `difflib` comparison implementation.
- **Excluding node_modules:** The shared `EXCLUDED_DIRECTORIES` configuration excludes matching directories and their nested contents from filesystem comparisons, JavaScript formatting, and code comparisons. Word reports also omit excluded paths from filesystem tables and code diff details.
- **Error Handling:** Retry handling and cleanup procedures are included to handle failures during execution.
- **Docker Lifecycle:** Docker Desktop is only shut down by the program if the program started it. An already-running Docker Desktop session is left running.

## 10. Expected Result

The final output is a Word report providing an overview of filesystem changes between two SGTM versions and detailed comparisons of modified JavaScript and JSON files.