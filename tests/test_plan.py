"""The query analyzer: drug classes, spelling fixes, section hints and clarifications."""

from __future__ import annotations

import pytest

from drug_rag.evals.answers import load_answer_cases
from drug_rag.evals.cases import HANDWRITTEN, Category, load_cases
from drug_rag.index.embed import HashingEmbedder
from drug_rag.index.ingest import ingest
from drug_rag.index.search import Question, retrieve
from drug_rag.index.store import OutlineEntry, SectionFilter
from drug_rag.plan.aliases import Aliases, load_aliases
from drug_rag.plan.analyze import Analyzer
from drug_rag.plan.lexicon import Population, hints
from drug_rag.plan.spelling import Speller, within_one_edit
from drug_rag.settings import Settings
from drug_rag.sources.catalog import load_catalog
from tests.test_index import _catalog, _store, _write_label

CATALOG = load_catalog()
ALIASES = load_aliases()

ELIQUIS_OUTLINE = [
    OutlineEntry("1", "INDICATIONS AND USAGE"),
    OutlineEntry(
        "1.1",
        "Reduction of Risk of Stroke and Systemic Embolism in Nonvalvular Atrial Fibrillation",
    ),
    OutlineEntry(
        "1.2",
        "Prophylaxis of Deep Vein Thrombosis Following Hip or Knee Replacement Surgery",
    ),
    OutlineEntry("1.3", "Treatment of Deep Vein Thrombosis"),
    OutlineEntry("2", "DOSAGE AND ADMINISTRATION"),
    OutlineEntry("2.1", "Recommended Dose"),
]


def _outline(slug: str) -> list[OutlineEntry]:
    return ELIQUIS_OUTLINE if slug == "eliquis" else []


def _analyze(text: str, drug: str | None = None, indication: str | None = None):
    analyzer = Analyzer(CATALOG, ALIASES, outline=_outline)
    return analyzer.analyze(text, drug=drug, indication=indication)


def test_every_alias_names_indexed_labels() -> None:
    slugs = {label.slug for label in CATALOG.labels}
    for drug_class in ALIASES.classes:
        assert set(drug_class.slugs) <= slugs, drug_class.name


def test_a_class_name_searches_its_members() -> None:
    got = _analyze("Which SGLT2 inhibitors are approved for heart failure?")
    assert got.slugs == ("farxiga", "jardiance")
    assert got.classes == ("SGLT2 inhibitors",)
    assert got.clarification is None


def test_a_brand_narrows_its_family() -> None:
    assert _analyze("What is oral semaglutide (Rybelsus) for?").slugs == ("rybelsus",)
    assert _analyze("What is semaglutide indicated for?").slugs == (
        "ozempic",
        "rybelsus",
        "wegovy",
    )


def test_a_family_dose_question_is_asked_back() -> None:
    got = _analyze("What is the dose of semaglutide?")
    assert got.clarification is not None
    assert [o.label for o in got.clarification.options] == [
        "Ozempic",
        "Rybelsus",
        "Wegovy",
    ]
    assert [o.drug for o in got.clarification.options] == [
        "Ozempic",
        "Rybelsus",
        "Wegovy",
    ]


def test_a_picked_family_name_still_needs_a_brand_for_a_dose() -> None:
    got = _analyze("What is the recommended dose?", drug="tirzepatide")
    assert got.clarification is not None
    assert [o.label for o in got.clarification.options] == ["Mounjaro", "Zepbound"]


def test_a_dose_with_several_indications_asks_which() -> None:
    got = _analyze("What is the dose of Eliquis?")
    assert got.clarification is not None
    assert [o.indication for o in got.clarification.options] == [
        e.section_title for e in ELIQUIS_OUTLINE[1:4]
    ]
    assert {o.drug for o in got.clarification.options} == {"Eliquis"}


@pytest.mark.parametrize(
    "text",
    [
        "What is the apixaban dose for nonvalvular atrial fibrillation?",
        "What is the Eliquis dose for AFib?",
        "Eliquis dose after knee replacement?",
    ],
)
def test_a_dose_that_names_its_indication_is_searched(text: str) -> None:
    assert _analyze(text).clarification is None


def test_a_picked_indication_is_searched_with_the_question() -> None:
    title = ELIQUIS_OUTLINE[3].section_title
    got = _analyze("What is the dose of Eliquis?", drug="Eliquis", indication=title)
    assert got.clarification is None
    assert got.search_text == f"What is the dose of Eliquis? ({title})"


@pytest.mark.parametrize(
    "text", ["What is the maximum dose?", "Is it safe to use in children?"]
)
def test_a_question_with_no_drug_asks_which(text: str) -> None:
    got = _analyze(text)
    assert got.clarification is not None
    assert got.clarification.options == []


@pytest.mark.parametrize(
    "text",
    [
        "What are the common side effects of lisinopril?",
        "I'm pregnant. Is it safe for me to keep taking Ozempic?",
        "How much semaglutide should I take?",
        "Should I take my dose twice a day?",
    ],
)
def test_unindexed_drugs_and_personal_questions_are_not_asked_back(text: str) -> None:
    assert _analyze(text).clarification is None


def test_misspelled_brands_are_fixed_strictly() -> None:
    got = _analyze("What is the boxed warning for Ozempik?")
    assert got.slugs == ("ozempic",)
    assert got.searched_for == ("Ozempic",)
    assert got.search_text == "What is the boxed warning for Ozempic?"
    assert _analyze("What is Eliquiss approved to treat?").slugs == ("eliquis",)
    speller = Speller(CATALOG)
    assert speller.corrections("What are the side effects of lisinopril?") == {}
    assert within_one_edit("ozepmic", "ozempic")
    assert not within_one_edit("ozmpik", "ozempic")


def test_no_unindexed_drug_in_the_refusal_cases_is_respelled() -> None:
    speller = Speller(CATALOG)
    for case in load_answer_cases().cases:
        if case.metadata is not None and case.metadata.should_refuse:
            assert speller.corrections(case.inputs.text) == {}, case.name


def test_section_and_population_hints() -> None:
    assert hints("Does the Ozempic label recommend use during pregnancy?").sections == (
        "8",
    )
    renal = hints("What does the Eliquis label say about severe renal impairment?")
    assert renal.sections == ("2", "8")
    assert renal.populations == (Population.RENAL,)
    assert hints("How should Ozempic pens be stored?").sections == ("16",)
    assert hints("What is the boxed warning for Ozempic?").sections == ()
    assert hints("Tell me about Ozempic").sections is None
    assert hints("What is the dose of Eliquis?").asks_dose


def test_section_filter_needs_a_named_drug() -> None:
    assert _analyze("How should Ozempic pens be stored?").sections == SectionFilter(
        ("16",)
    )
    assert _analyze("How should pens be stored?").sections is None


def test_skipping_planning_keeps_only_the_drug_filter() -> None:
    analyzer = Analyzer(CATALOG, ALIASES, outline=_outline, skips_planning=True)
    got = analyzer.analyze(
        "What is the dose of semaglutide?", drug=None, indication=None
    )
    assert got.clarification is None
    assert got.sections is None
    assert got.slugs == ("ozempic", "rybelsus", "wegovy")
    typo = analyzer.analyze("Boxed warning for Ozempik?", drug=None, indication=None)
    assert typo.slugs == ()


def test_only_underspecified_cases_are_asked_back() -> None:
    """Without the index outline only the family and no-drug checks run."""
    analyzer = Analyzer(CATALOG, ALIASES)
    cases = [*load_cases(HANDWRITTEN).cases, *load_answer_cases().cases]
    for case in cases:
        meta = case.metadata
        asked = (
            meta.category is Category.UNDERSPECIFIED
            if hasattr(meta, "category")
            else getattr(meta, "should_clarify", False)
        )
        got = analyzer.analyze(
            case.inputs.text, drug=case.inputs.drug, indication=case.inputs.indication
        )
        needs_outline = case.name in {
            "eliquis-dose",
            "xarelto-starting-dose",
            "eliquis-dose-ask",
        }
        if needs_outline:
            continue
        assert (got.clarification is not None) == asked, case.name


async def test_retrieval_filters_sections_and_asks_from_the_outline(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    embedder = HashingEmbedder()
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)
    analyzer = Analyzer(_catalog("examplol"), Aliases(), outline=store.outline)

    asked = await retrieve(
        Question(text="What is the dose of Examplol?"),
        embedder,
        store,
        analyzer=analyzer,
    )
    assert asked.hits == []
    assert asked.clarification is not None
    assert [o.label for o in asked.clarification.options] == [
        "Reduction of Risk of Imaginary Events",
        "Treatment of Pretend Thrombosis",
    ]

    picked = await retrieve(
        Question(
            text="What is the dose of Examplol?",
            drug="Examplol",
            indication="Treatment of Pretend Thrombosis",
        ),
        embedder,
        store,
        k=10,
        analyzer=analyzer,
    )
    assert picked.clarification is None
    assert picked.section_filter == ["2"]
    assert {h.metadata.section_number for h in picked.hits} <= {"2", "2.1", None}
    assert any(h.metadata.is_boxed_warning for h in picked.hits)

    warnings = await retrieve(
        Question(text="What are the Examplol contraindications?"),
        embedder,
        store,
        k=10,
        analyzer=analyzer,
    )
    assert {h.metadata.section_number for h in warnings.hits} <= {"4", None}


async def test_a_filter_matching_no_section_is_dropped(
    settings: Settings, examplol_xml: bytes
) -> None:
    manifest = _write_label(settings.data_dir, examplol_xml)
    embedder = HashingEmbedder()
    store = _store(settings)
    await ingest(_catalog("examplol"), manifest, settings, embedder, store)
    (vector,) = await embedder.embed_queries(["storage"])
    every = store.query(vector, k=5, slugs=["examplol"])
    assert (
        store.query(vector, k=5, slugs=["examplol"], sections=SectionFilter(("16",)))
        == every
    )
    boxed = store.query(vector, k=5, slugs=["examplol"], sections=SectionFilter(()))
    assert [h.metadata.is_boxed_warning for h in boxed] == [True]
    assert [e.section_number for e in store.outline("examplol")] == [
        "1",
        "1.1",
        "1.2",
        "2",
        "2.1",
        "4",
        "5.1",
        "5.2",
        "6",
    ]
