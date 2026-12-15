"""Read the identifying header of an SPL (Structured Product Labeling) XML file.

Only the document-level fields are read here: set ID, version, effective date and
title. Section parsing lives in ``drug_rag.parse``.
"""

from __future__ import annotations

import datetime as dt
import re
import xml.etree.ElementTree as ET
from uuid import UUID

from pydantic import BaseModel, ConfigDict

HL7 = "urn:hl7-org:v3"
NS = {"v3": HL7}


class SplHeaderError(ValueError):
    """The bytes are not an SPL document, or a required header field is missing."""


class SplHeader(BaseModel):
    model_config = ConfigDict(frozen=True)

    document_id: UUID
    set_id: UUID
    version: int
    effective_date: dt.date
    title: str


def _text(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    return re.sub(r"\s+", " ", "".join(elem.itertext())).strip()


def _attr(root: ET.Element, path: str, attr: str) -> str:
    elem = root.find(path, NS)
    value = elem.get(attr) if elem is not None else None
    if value is None or not value.strip():
        raise SplHeaderError(f"SPL is missing {path}/@{attr}")
    return value


def read_spl_header(xml_bytes: bytes) -> SplHeader:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise SplHeaderError(f"not well-formed XML: {exc}") from exc
    if root.tag != f"{{{HL7}}}document":
        raise SplHeaderError(
            f"root element is {root.tag!r}, expected an HL7 v3 document"
        )

    effective = _attr(root, "v3:effectiveTime", "value")
    try:
        effective_date = dt.datetime.strptime(effective[:8], "%Y%m%d").date()
    except ValueError as exc:
        raise SplHeaderError(f"bad effectiveTime {effective!r}") from exc

    return SplHeader(
        document_id=UUID(_attr(root, "v3:id", "root")),
        set_id=UUID(_attr(root, "v3:setId", "root")),
        version=int(_attr(root, "v3:versionNumber", "value")),
        effective_date=effective_date,
        title=_text(root.find("v3:title", NS)),
    )
