"""Byte-level locators for SpreadsheetML elements. Parts are never re-serialized."""

import re

# A <c> element with the given r="..." (optionally namespace-prefixed), self-closing or with content.
# Attribute values never contain a raw '>' in well-formed OOXML, so [^>]* stays inside the start tag.
_CELL_TEMPLATE = rb'<(?P<p>(?:[A-Za-z_][\w.-]*:)?)c\b(?P<attrs>[^>]*?\sr="%s"[^>]*?)(?:/>|>(?P<body>.*?)</(?P=p)c>)'

CALCPR_RE = re.compile(
    rb"<(?P<p>(?:[A-Za-z_][\w.-]*:)?)calcPr\b(?P<attrs>[^>]*?)(?:/>|>\s*</(?P=p)calcPr>)",
    re.DOTALL,
)
# Elements that may follow calcPr inside <workbook>, in schema order.
_AFTER_CALCPR_RE = re.compile(
    rb"<(?:[A-Za-z_][\w.-]*:)?(?:oleSize|customWorkbookViews|pivotCaches|smartTagPr|smartTagTypes"
    rb"|webPublishing|fileRecoveryPr|webPublishObjects|extLst)\b|</(?:[A-Za-z_][\w.-]*:)?workbook>"
)


def cell_matches(xml: bytes, ref: str) -> list[re.Match[bytes]]:
    pattern = re.compile(_CELL_TEMPLATE % re.escape(ref.encode()), re.DOTALL)
    return list(pattern.finditer(xml))


def calcpr_insert_position(workbook_xml: bytes) -> int | None:
    m = _AFTER_CALCPR_RE.search(workbook_xml)
    return m.start() if m else None


_ROW_TEMPLATE = rb'<(?P<p>(?:[A-Za-z_][\w.-]*:)?)row\b(?P<attrs>[^>]*?\sr="%d"[^>]*?)(?:(?P<empty>/>)|>(?P<body>.*?)</(?P=p)row>)'
_CELL_REF_RE = re.compile(rb'<(?:[A-Za-z_][\w.-]*:)?c\b[^>]*?\sr="(?P<col>[A-Z]+)\d+"')
_COL_RE = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?col\b(?P<attrs>[^>]*?)/?>")


def row_matches(xml: bytes, row: int) -> list[re.Match[bytes]]:
    return list(re.compile(_ROW_TEMPLATE % row, re.DOTALL).finditer(xml))


def cell_columns(row_body: bytes) -> list[tuple[str, int]]:
    """(column letters, offset within the row body) of each <c> in a row body."""
    return [(m["col"].decode(), m.start()) for m in _CELL_REF_RE.finditer(row_body)]


def attr(attrs: bytes, name: str) -> str | None:
    m = re.search(rb'\s%s="([^"]*)"' % name.encode(), attrs)
    return m.group(1).decode() if m else None


def column_style(xml: bytes, col: int) -> str | None:
    """Style index of the <col> range covering `col`, if it sets one."""
    for m in _COL_RE.finditer(xml):
        lo, hi = attr(m["attrs"], "min"), attr(m["attrs"], "max")
        if lo and hi and int(lo) <= col <= int(hi):
            return attr(m["attrs"], "style")
    return None
