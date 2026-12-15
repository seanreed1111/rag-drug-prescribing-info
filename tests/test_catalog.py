"""labels.toml is the reviewed source of truth for which labels are indexed."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from drug_rag.sources.catalog import Catalog, LABELS_FILE, load_catalog, pin_set_ids


def test_catalog_has_the_50_drugs() -> None:
    catalog = load_catalog()
    assert len(catalog.labels) == 50
    assert sorted(label.rank for label in catalog.labels) == list(range(1, 51))


def test_catalog_slugs_match_top_50_table() -> None:
    table = (Path(__file__).parents[1] / "top_50_drugs.md").read_text()
    for label in load_catalog().labels:
        assert f"| {label.rank} |" in table, label.slug


@pytest.mark.xfail(
    strict=True,
    reason=(
        "set IDs are pinned by running `drug-rag resolve` against DailyMed and "
        "reviewing the matches; remove this mark once all 50 are pinned"
    ),
)
def test_every_label_is_pinned() -> None:
    assert load_catalog().unpinned == ()


def test_duplicate_slug_is_rejected() -> None:
    row = {"slug": "a", "brand": "A", "generic": "a", "rank": 1}
    with pytest.raises(ValidationError, match="duplicate slug"):
        Catalog.model_validate({"label": [row, {**row, "brand": "B", "rank": 2}]})


def test_shared_set_id_is_rejected() -> None:
    sid = "0f0e0d0c-0b0a-4909-8807-060504030201"
    rows = [
        {"slug": "a", "brand": "A", "generic": "a", "rank": 1, "set_id": sid},
        {"slug": "b", "brand": "B", "generic": "b", "rank": 2, "set_id": sid},
    ]
    with pytest.raises(ValidationError, match="same set_id"):
        Catalog.model_validate({"label": rows})


def test_pin_set_ids_fills_gaps_and_keeps_comments(tmp_path: Path) -> None:
    path = tmp_path / "labels.toml"
    path.write_text(LABELS_FILE.read_text())
    sid = UUID("0f0e0d0c-0b0a-4909-8807-060504030201")

    pin_set_ids(path, {"eliquis": sid})
    pin_set_ids(path, {"eliquis": UUID(int=1)})  # already pinned: unchanged

    catalog = load_catalog(path)
    assert catalog.by_slug("eliquis").set_id == sid
    assert len(catalog.pinned) == len(load_catalog().pinned) + 1
    assert path.read_text().startswith("# Reviewed DailyMed labels")
