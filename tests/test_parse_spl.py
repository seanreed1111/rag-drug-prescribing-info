"""SPL parsing on the synthetic Examplol label (real SPL structure, made-up text)."""

from __future__ import annotations

from drug_rag.parse.chunk import chunk_label, estimate_tokens
from drug_rag.parse.spl import SectionKind, parse_spl


def test_boxed_warning_is_its_own_section(examplol_xml: bytes) -> None:
    label = parse_spl(examplol_xml)
    (boxed,) = label.boxed_warnings
    assert boxed.loinc_code == "34066-1"
    assert boxed.title.startswith("WARNING: (A) PREMATURE DISCONTINUATION")
    assert "Spinal/epidural hematoma" in boxed.text


def test_highlights_and_recent_major_changes_are_kept(examplol_xml: bytes) -> None:
    label = parse_spl(examplol_xml)
    kinds = [s.kind for s in label.sections]
    assert SectionKind.RECENT_MAJOR_CHANGES in kinds
    highlights = [s for s in label.sections if s.kind is SectionKind.HIGHLIGHTS]
    assert {h.title for h in highlights} == {
        "Highlights: WARNING: (A) PREMATURE DISCONTINUATION OF EXAMPLOL INCREASES "
        "THE RISK OF THROMBOTIC EVENTS (B) SPINAL/EPIDURAL HEMATOMA",
        "Highlights: INDICATIONS AND USAGE",
    }


def test_title_case_subsections_are_found(examplol_xml: bytes) -> None:
    label = parse_spl(examplol_xml)
    bleeding = label.by_number("5.1")
    assert bleeding.title == "Bleeding Risk"
    assert bleeding.path == ("5 WARNINGS AND PRECAUTIONS", "5.1 Bleeding Risk")
    assert label.by_number("1.1").title == "Reduction of Risk of Imaginary Events"


def test_product_data_section_is_skipped(examplol_xml: bytes) -> None:
    label = parse_spl(examplol_xml)
    assert all(s.loinc_code != "48780-1" for s in label.sections)


def test_no_empty_sections(examplol_xml: bytes) -> None:
    assert all(s.text.strip() for s in parse_spl(examplol_xml).sections)


def test_parent_text_and_children_are_separate(examplol_xml: bytes) -> None:
    label = parse_spl(examplol_xml)
    dosage = label.by_number("2")
    assert dosage.text == "Take Examplol by mouth with or without food."
    assert "Table 1" not in dosage.text
    assert "Table 1: Recommended Dosage" in label.by_number("2.1").text


def test_tables_and_lists_render_as_text(examplol_xml: bytes) -> None:
    label = parse_spl(examplol_xml)
    assert (
        "| Pretend thrombosis | 10 mg twice daily for 7 days, then 5 mg twice daily |"
        in (label.by_number("2.1").text)
    )
    assert "- Active pathological bleeding" in label.by_number("4").text


def test_chunks_carry_context_header_and_citation_fields(examplol_xml: bytes) -> None:
    label = parse_spl(examplol_xml)
    chunks = chunk_label(label, slug="examplol", brand="Examplol", generic="examplomab")
    bleeding = next(c for c in chunks if c.metadata.section_number == "5.1")
    assert bleeding.text.startswith(
        "Examplol (examplomab) > 5 WARNINGS AND PRECAUTIONS > 5.1 Bleeding Risk\n\n"
    )
    assert bleeding.metadata.version == 27
    assert str(bleeding.metadata.set_id) == "0f0e0d0c-0b0a-4909-8807-060504030201"
    assert len({c.id for c in chunks}) == len(chunks)
    boxed = [c for c in chunks if c.metadata.is_boxed_warning]
    assert len(boxed) == 1


def test_long_sections_split_on_blocks_but_tables_stay_whole(
    examplol_xml: bytes,
) -> None:
    label = parse_spl(examplol_xml)
    chunks = chunk_label(
        label, slug="examplol", brand="Examplol", generic="examplomab", max_tokens=20
    )
    dosage = [c for c in chunks if c.metadata.section_number == "2.1"]
    assert len(dosage) == 2
    assert all(c.metadata.parts == 2 for c in dosage)
    table_part = dosage[1].text
    assert "Table 1: Recommended Dosage" in table_part
    assert "| Imaginary events | 5 mg twice daily |" in table_part
    assert estimate_tokens(table_part) > 20  # kept whole although over the limit
