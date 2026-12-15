from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def examplol_xml() -> bytes:
    return (FIXTURES / "spl" / "examplol.xml").read_bytes()
