"""Shared helpers for writer/verifier tests: specs from fixture layouts and sample answers."""

import io
import json
import zipfile
from pathlib import Path

from qfill.xlsx.models import LayoutMapping, QuestionnaireSpec, TargetKind
from qfill.xlsx.reader import open_workbook
from qfill.xlsx.spec import build_spec
from qfill.xlsx.writer import CellWrite

ROOT = Path(__file__).resolve().parent.parent
PIEDPIPER = ROOT / "templates/empty-questionnaire-piedpiper.xlsx"
SAMPLE = ROOT / "templates/sample-questionnaire-empty_v4.xlsx"
LAYOUTS = ROOT / "tests/fixtures/layouts"


def spec_for(path: Path, layout: str | None = None) -> QuestionnaireSpec:
    layout = layout or path.stem
    mapping = LayoutMapping.model_validate(
        json.loads((LAYOUTS / f"{layout}.json").read_text())
    )
    return build_spec(open_workbook(path), mapping)


def answers_for(
    spec: QuestionnaireSpec, *, rating: int = 4, choice_index: int = 0
) -> list[CellWrite]:
    """One valid answer for every target cell."""
    writes = []
    for q in spec.questions:
        for t in q.targets:
            if t.kind is TargetKind.RATING:
                value: str | int = rating
            elif t.kind is TargetKind.CHOICE:
                value = t.options[choice_index]
            else:
                value = f"Answer to {q.id}: encrypted <AES-256> & audited\nsecond line"
            writes.append(CellWrite(sheet=q.sheet, cell=t.cell, value=value))
    return writes


def read_part(data: bytes, name: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return zf.read(name)


def rewrite_part(data: bytes, name: str, transform) -> bytes:
    """Copy a zip, applying `transform` to one part (keeps entry metadata)."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as zin, zipfile.ZipFile(out, "w") as zout:
        for info in zin.infolist():
            body = zin.read(info)
            attr = info.external_attr
            zout.writestr(
                info,
                transform(body) if info.filename == name else body,
                compress_type=info.compress_type,
            )
            zout.infolist()[-1].external_attr = attr
    return out.getvalue()
