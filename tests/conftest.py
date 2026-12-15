from __future__ import annotations

from pathlib import Path

import pytest

from drug_rag.settings import Settings

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def examplol_xml() -> bytes:
    return (FIXTURES / "spl" / "examplol.xml").read_bytes()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", chroma_dir=tmp_path / "chroma")
