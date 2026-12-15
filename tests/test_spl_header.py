from __future__ import annotations

import datetime as dt
from uuid import UUID

import pytest

from drug_rag.sources.spl_header import SplHeaderError, read_spl_header


def test_reads_identity_fields(examplol_xml: bytes) -> None:
    header = read_spl_header(examplol_xml)
    assert header.set_id == UUID("0f0e0d0c-0b0a-4909-8807-060504030201")
    assert header.version == 27
    assert header.effective_date == dt.date(2026, 2, 12)
    assert "EXAMPLOL" in header.title


@pytest.mark.parametrize(
    "payload",
    [b"not xml", b"<html><body>Service unavailable</body></html>"],
)
def test_rejects_non_spl(payload: bytes) -> None:
    with pytest.raises(SplHeaderError):
        read_spl_header(payload)
