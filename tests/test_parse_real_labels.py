"""Golden tests on the real DailyMed labels.

They need the XML that `drug-rag download` writes to data/spl, so they're marked
`labels` and left out of the default run. Run them with `uv run pytest -m labels`.
CI runs them in the `labels` job once data/manifest.json is committed.
"""

from __future__ import annotations

import pytest

from drug_rag.parse.spl import ParsedLabel, SectionKind, parse_spl
from drug_rag.settings import get_settings
from drug_rag.sources.manifest import Manifest

pytestmark = pytest.mark.labels


def _manifest() -> Manifest:
    settings = get_settings()
    if not settings.manifest_path.exists():
        pytest.skip("no data/manifest.json yet; run `drug-rag download` first")
    return Manifest.load(settings.manifest_path)


def _parse(slug: str) -> ParsedLabel:
    settings = get_settings()
    entry = _manifest().entries.get(slug)
    if entry is None:
        pytest.skip(f"{slug} is not in the manifest")
    return parse_spl((settings.data_dir / entry.path).read_bytes())


def test_every_label_parses_into_non_empty_sections() -> None:
    settings = get_settings()
    manifest = _manifest()
    for slug, entry in manifest.entries.items():
        label = parse_spl((settings.data_dir / entry.path).read_bytes())
        assert str(label.set_id) == str(entry.set_id), slug
        sections = [s for s in label.sections if s.kind is SectionKind.SECTION]
        assert len(sections) > 2, slug
        assert all(s.text.strip() for s in label.sections), slug


def test_eliquis_keeps_its_boxed_warning() -> None:
    boxed = _parse("eliquis").boxed_warnings
    assert len(boxed) == 1
    assert "SPINAL/EPIDURAL HEMATOMA" in boxed[0].title.upper()


def test_keytruda_has_melanoma_subsection() -> None:
    assert _parse("keytruda").by_number("1.1").title == "Melanoma"


def test_vyndaqel_has_more_than_two_sections() -> None:
    label = _parse("vyndaqel")
    assert len({s.path[0] for s in label.sections if s.kind is SectionKind.SECTION}) > 2
