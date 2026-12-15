"""Split an SPL XML label into sections by their LOINC codes.

Unlike the old PDF parser, nothing before "1 INDICATIONS AND USAGE" is lost: the
boxed warning, Recent Major Changes and each section's Highlights excerpt become
sections of their own, and subsections are found from the XML tree, not from the
case of their titles. Tables stay whole.
"""

from __future__ import annotations

import datetime as dt
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from drug_rag.sources.spl_header import HL7, NS, read_spl_header

LOINC_SYSTEM = "2.16.840.1.113883.6.1"
BOXED_WARNING = "34066-1"
RECENT_MAJOR_CHANGES = "43683-2"
# Sections with no prose to search: product data tables and package label images.
SKIPPED_CODES = frozenset({"48780-1", "51945-4"})

_NUMBERED_TITLE = re.compile(r"^\s*(\d+(?:\.\d+)*)\s+(.+?)\s*$", re.DOTALL)
_WS = re.compile(r"[ \t\r\f\v]+")


class SectionKind(StrEnum):
    BOXED_WARNING = "boxed_warning"
    RECENT_MAJOR_CHANGES = "recent_major_changes"
    HIGHLIGHTS = "highlights"
    SECTION = "section"


class LabelSection(BaseModel):
    """One searchable unit of a label: a section's own text, without its children."""

    model_config = ConfigDict(frozen=True)

    section_id: str
    loinc_code: str
    kind: SectionKind
    number: str | None
    title: str
    path: tuple[str, ...]
    text: str
    depth: int

    @property
    def is_boxed_warning(self) -> bool:
        return self.kind is SectionKind.BOXED_WARNING


class ParsedLabel(BaseModel):
    model_config = ConfigDict(frozen=True)

    set_id: UUID
    version: int
    effective_date: dt.date
    title: str
    sections: tuple[LabelSection, ...]

    def by_number(self, number: str) -> LabelSection:
        for section in self.sections:
            if section.number == number and section.kind is SectionKind.SECTION:
                return section
        raise KeyError(number)

    @property
    def boxed_warnings(self) -> tuple[LabelSection, ...]:
        return tuple(s for s in self.sections if s.is_boxed_warning)


def _tag(elem: ET.Element) -> str:
    return elem.tag.removeprefix(f"{{{HL7}}}")


def _inline(elem: ET.Element) -> str:
    """Text of an element and its inline children, on one line."""
    parts: list[str] = [elem.text or ""]
    for child in elem:
        tag = _tag(child)
        if tag == "br":
            parts.append("\n")
        elif tag not in {"renderMultiMedia", "footnoteRef"}:
            parts.append(_inline(child))
        parts.append(child.tail or "")
    return "".join(parts)


def _clean(text: str) -> str:
    lines = (_WS.sub(" ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _table(elem: ET.Element) -> str:
    lines: list[str] = []
    caption = elem.find("v3:caption", NS)
    if caption is not None:
        lines.append(_clean(_inline(caption)))
    for row in elem.iter(f"{{{HL7}}}tr"):
        cells = [
            _clean(_inline(cell)).replace("\n", " ")
            for cell in row
            if _tag(cell) in {"td", "th"}
        ]
        if any(cells):
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _blocks(elem: ET.Element) -> Iterator[str]:
    """Block-level text: paragraphs, list items and whole tables, in order."""
    loose = _clean(elem.text or "")
    if loose:
        yield loose
    for child in elem:
        tag = _tag(child)
        if tag == "table":
            yield _table(child)
        elif tag == "list":
            for item in child.findall("v3:item", NS):
                nested = list(_blocks(item))
                if nested:
                    yield "- " + "\n  ".join(nested)
        elif tag in {"paragraph", "caption"}:
            text = _clean(_inline(child))
            if text:
                yield text
        elif tag in {"renderMultiMedia"}:
            pass
        else:
            yield from _blocks(child)
        tail = _clean(child.tail or "")
        if tail:
            yield tail


def _text_of(section: ET.Element) -> str:
    text = section.find("v3:text", NS)
    return "\n\n".join(_blocks(text)) if text is not None else ""


def _excerpt_of(section: ET.Element) -> str:
    texts = section.findall("v3:excerpt/v3:highlight/v3:text", NS)
    return "\n\n".join("\n\n".join(_blocks(t)) for t in texts)


def _split_title(raw: str) -> tuple[str | None, str]:
    match = _NUMBERED_TITLE.match(raw)
    if match:
        number = str(match.group(1))
        return number, _clean(match.group(2)).replace("\n", " ")
    return None, raw


def _code(section: ET.Element) -> str:
    code = section.find("v3:code", NS)
    return (code.get("code") if code is not None else None) or ""


def _walk(
    section: ET.Element, parents: tuple[str, ...], depth: int
) -> Iterator[LabelSection]:
    code = _code(section)
    if code in SKIPPED_CODES:
        return
    id_elem = section.find("v3:id", NS)
    section_id = (id_elem.get("root") if id_elem is not None else None) or ""
    raw_title = (
        _clean(_inline(t)) if (t := section.find("v3:title", NS)) is not None else ""
    )
    raw_title = raw_title.replace("\n", " ")
    number, title = _split_title(raw_title)
    label = raw_title or code
    path = (*parents, label)

    if code == BOXED_WARNING:
        kind = SectionKind.BOXED_WARNING
    elif code == RECENT_MAJOR_CHANGES:
        kind = SectionKind.RECENT_MAJOR_CHANGES
    else:
        kind = SectionKind.SECTION

    own = _text_of(section)
    excerpt = _excerpt_of(section)
    if kind is SectionKind.RECENT_MAJOR_CHANGES:
        own, excerpt = "\n\n".join(p for p in (own, excerpt) if p), ""

    if own:
        yield LabelSection(
            section_id=section_id,
            loinc_code=code,
            kind=kind,
            number=number,
            title=title or label,
            path=path,
            text=own,
            depth=depth,
        )
    if excerpt:
        yield LabelSection(
            section_id=f"{section_id}#highlights",
            loinc_code=code,
            kind=SectionKind.HIGHLIGHTS,
            number=number,
            title=f"Highlights: {title or label}",
            path=(*path, "Highlights"),
            text=excerpt,
            depth=depth,
        )
    for child in section.findall("v3:component/v3:section", NS):
        yield from _walk(child, path, depth + 1)


def parse_spl(xml_bytes: bytes) -> ParsedLabel:
    header = read_spl_header(xml_bytes)
    root = ET.fromstring(xml_bytes)
    body = root.find("v3:component/v3:structuredBody", NS)
    sections: list[LabelSection] = []
    if body is not None:
        for top in body.findall("v3:component/v3:section", NS):
            sections.extend(_walk(top, (), 0))
    return ParsedLabel(
        set_id=header.set_id,
        version=header.version,
        effective_date=header.effective_date,
        title=header.title,
        sections=tuple(sections),
    )
