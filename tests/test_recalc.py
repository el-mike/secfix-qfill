"""D4 recalc test: filled values must drive the workbook's own formulas (LibreOffice headless).

LibreOffice 7.x ignores `fullCalcOnLoad` with its default settings (OOXML files are never
recalculated on load), so the converter runs with OOXMLRecalcMode=0 (always recalculate). That
proves the written cells feed the formulas correctly; the flag itself is asserted on the XML.
Excel honours `fullCalcOnLoad`; LibreOffice needs its own setting.
"""

import io
import shutil
import subprocess

import openpyxl
import pytest
from xlsx_helpers import SAMPLE, answers_for, read_part, spec_for

from qfill.xlsx.verify import verify_workbook
from qfill.xlsx.writer import CellWrite, fill_workbook

SOFFICE = shutil.which("soffice") or shutil.which("libreoffice")
pytestmark = pytest.mark.skipif(
    SOFFICE is None, reason="LibreOffice (soffice) not installed"
)

ALWAYS_RECALC = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry"
           xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<item oor:path="/org.openoffice.Office.Calc/Formula/Load">
  <prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop>
</item>
</oor:items>
"""


@pytest.fixture(scope="module")
def recalculated(tmp_path_factory):
    """Fill the sample twice (3 and 5 access-control responses) and recalculate both files."""
    tmp = tmp_path_factory.mktemp("recalc")
    profile = tmp / "profile"
    (profile / "user").mkdir(parents=True)
    (profile / "user/registrymodifications.xcu").write_text(ALWAYS_RECALC)

    source, spec = SAMPLE.read_bytes(), spec_for(SAMPLE)
    three = [
        CellWrite(sheet="access control", cell=f"B{r}", value="In place")
        for r in (5, 6, 7)
    ]
    three.append(
        CellWrite(sheet="access control", cell="C8", value="comment only, no response")
    )
    cases = {"three": three, "all": answers_for(spec)}
    (tmp / "in").mkdir()
    filled = {}
    for name, writes in cases.items():
        data = fill_workbook(source, spec, writes)
        report = verify_workbook(source, data, spec, writes)
        assert report.ok, report.unexpected_diffs
        (tmp / "in" / f"{name}.xlsx").write_bytes(data)
        filled[name] = data

    subprocess.run(
        [
            SOFFICE,
            f"-env:UserInstallation={profile.as_uri()}",
            "--headless",
            "--convert-to",
            "xlsx",
            "--outdir",
            str(tmp / "out"),
            *(str(tmp / "in" / f"{name}.xlsx") for name in cases),
        ],
        check=True,
        capture_output=True,
        timeout=180,
    )
    books = {
        name: openpyxl.load_workbook(tmp / "out" / f"{name}.xlsx", data_only=True)
        for name in cases
    }
    return filled, books


def test_full_calc_on_load_flag_is_set(recalculated):
    filled, _ = recalculated
    for data in filled.values():
        assert b'<calcPr calcId="191029" fullCalcOnLoad="1"/>' in read_part(
            data, "xl/workbook.xml"
        )


def test_summary_counts_follow_filled_responses(recalculated):
    _, books = recalculated
    three, everything = books["three"], books["all"]
    # Summary C8 = 'access control'!W1 = rows with a Response (B) filled.
    assert three["Summary"]["C8"].value == 3
    assert three["Summary"]["E8"].value == pytest.approx(0.6)
    assert three["access control"]["B3"].value == "Answered: 3/5"
    assert everything["Summary"]["C8"].value == 5
    assert everything["Summary"]["E8"].value == pytest.approx(1.0)
    assert everything["access control"]["B3"].value == "Answered: 5/5"
    # C9/C10 come from 'data security & cryptography'!W1, already #REF! in the template (D4).


def test_template_cached_values_are_stale_before_recalc():
    """Without recalculation the cached counts stay at 0: why D4 sets the flag."""
    source, spec = SAMPLE.read_bytes(), spec_for(SAMPLE)
    data = fill_workbook(source, spec, answers_for(spec))
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    assert wb["Summary"]["C8"].value == 0
