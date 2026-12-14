from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"
KB = ROOT / "kb"

# Source workbooks are read-only inputs; these hashes guard against accidental modification.
SOURCE_FILES = {
    "templates/empty-questionnaire-piedpiper.xlsx": "222c23d3ca1ca02d477e02fe3383b50048875ff72fbd3f8a48bace1c27abc8c2",
    "templates/sample-questionnaire-empty_v4.xlsx": "46302101fa9ce2eb9008ddaab9fdeb11576156874e6536a7145d38b2e08fb156",
    "kb/completed-questionnaire-piedpiper-v4.xlsx": "9ba7a0f00fd59d8d2bf91ba57ce516d79236272cd172969daeecd28c8ad0835c",
}


@pytest.fixture(scope="session")
def root_dir() -> Path:
    return ROOT


@pytest.fixture(scope="session")
def templates_dir() -> Path:
    return TEMPLATES


@pytest.fixture(scope="session")
def kb_dir() -> Path:
    return KB
