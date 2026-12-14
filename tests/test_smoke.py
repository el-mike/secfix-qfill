import hashlib
import zipfile

import pytest

from conftest import SOURCE_FILES
from qfill import __version__
from qfill.cli import main


def test_dependencies_import():
    import anthropic  # noqa: F401
    import lxml.etree  # noqa: F401
    import pydantic  # noqa: F401


def test_cli_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


@pytest.mark.parametrize("name,sha256", SOURCE_FILES.items())
def test_source_workbooks_present_and_unmodified(root_dir, name, sha256):
    path = root_dir / name
    assert path.exists(), f"missing {path}"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == sha256
    with zipfile.ZipFile(path) as zf:
        assert zf.testzip() is None
        assert "xl/workbook.xml" in zf.namelist()
