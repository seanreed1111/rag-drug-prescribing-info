"""``drug-rag`` command line, built on pydantic-settings' CLI support.

drug-rag resolve            suggest set IDs for unpinned labels
drug-rag resolve --write    also pin the suggestions that have one clear match
drug-rag download           fetch every pinned label as SPL XML
drug-rag download --only eliquis,keytruda
drug-rag refresh            which labels have a newer version (--apply downloads and re-indexes them)
drug-rag ingest --dry-run   parse and chunk every label, no embedding cost
drug-rag ingest             embed and index (needs DRUG_RAG_COHERE_API_KEY in .env)
drug-rag search "What is the boxed warning for Eliquis?" --drug Eliquis
drug-rag evals check        offline dataset checks
drug-rag evals generate     rebuild evals/datasets/generated.yaml from the labels
drug-rag evals run --suite safety
drug-rag evals sample-faithfulness   write answers for a person to label, balanced by kind
drug-rag evals label                 label them at the keyboard, one answer at a time
drug-rag evals calibrate             check the faithfulness judge against those labels
drug-rag ask "What is the boxed warning for Eliquis?"   needs both keys
drug-rag serve              HTTP API on 127.0.0.1:8000 (POST /ask, GET /labels)
"""

from __future__ import annotations

import asyncio
import sys
from collections import Counter

import structlog
from pydantic import BaseModel, Field
from pydantic_settings import (
    BaseSettings,
    CliApp,
    CliPositionalArg,
    CliSubCommand,
    SettingsConfigDict,
)

from drug_rag.answer.answer import FOOTER, Answer
from drug_rag.plan.clarify import Clarification
from drug_rag.evals.floor import (
    DEFAULT_MAX_FALSE_ABSTAIN,
    FloorPoint,
    suggest_floor,
    top_scores,
)
from drug_rag.evals.answers import load_answer_cases
from drug_rag.evals.cases import GENERATED, HANDWRITTEN, THRESHOLDS, load_cases
from drug_rag.evals.generate import check_cases, generate_cases, save_dataset
from drug_rag.evals.faithfulness import (
    CALIBRATION,
    LABELS,
    MIN_LABELS,
    Calibration,
    UnlabeledError,
    Judge,
    calibrate,
    faithfulness_cases,
    labels_sha256,
    load_labels,
    save_labels,
)
from drug_rag.evals.labeling import label_answers, sample_labels
from drug_rag.evals.suites import (
    Suite,
    Thresholds,
    failures,
    run_answer_suite,
    run_faithfulness_suite,
    run_suite,
)
from drug_rag.index.ingest import (
    DuplicateChunkIdError,
    IncompleteIndexError,
    LabelFileChangedError,
    MissingLabelsError,
    ingest,
    plan,
)
from drug_rag.index.drugs import DrugMatcher, UnknownDrugError
from drug_rag.index.search import Question
from drug_rag.index.keyword import KeywordIndexMissingError
from drug_rag.index.store import EmbeddingModelMismatchError
from drug_rag import wiring
from drug_rag.log import configure_logging
from drug_rag.tracing import configure_tracing
from drug_rag.settings import Settings, get_settings
from drug_rag.sources.catalog import LABELS_FILE, load_catalog, pin_set_ids
from drug_rag.sources.dailymed import DailyMedClient
from drug_rag.sources.download import (
    SetIdMismatchError,
    UnpinnedLabelsError,
    download_labels,
)
from drug_rag.sources.manifest import Manifest
from drug_rag.sources.openfda import OpenFdaClient
from drug_rag.sources.refresh import Freshness, check_freshness
from drug_rag.sources.resolve import is_confident, suggest

log = structlog.get_logger(__name__)


def _client() -> DailyMedClient:
    settings = get_settings()
    return DailyMedClient(
        settings.dailymed_base_url, timeout_seconds=settings.http_timeout_seconds
    )


class Resolve(BaseModel):
    """Suggest DailyMed set IDs for labels in labels.toml that have none."""

    write: bool = Field(
        default=False,
        description="Pin suggestions with exactly one exact-title match. Review the diff.",
    )

    async def cli_cmd(self) -> None:
        catalog = load_catalog()
        todo = catalog.unpinned
        if not todo:
            print("Every label is pinned.")
            return
        limit = asyncio.Semaphore(get_settings().download_concurrency)
        async with _client() as client:
            suggestions = await asyncio.gather(
                *(suggest(client, label, limit) for label in todo)
            )

        chosen = {}
        for s in suggestions:
            confident = is_confident(s)
            mark = "ok " if confident else "?? "
            print(f"{mark}{s.label.slug} ({s.label.brand} / {s.label.generic})")
            for hit in s.candidates[:5]:
                print(
                    f"      {hit.set_id}  v{hit.version}  {hit.published_date}  {hit.title}"
                )
            if not s.candidates:
                print("      no candidates found")
            if confident and s.best is not None:
                chosen[s.label.slug] = s.best.set_id

        print(
            f"\n{len(chosen)} of {len(todo)} have one clear match; "
            f"{len(todo) - len(chosen)} need a manual pick."
        )
        if self.write and chosen:
            pin_set_ids(LABELS_FILE, chosen)
            print(f"Pinned {len(chosen)} set IDs in {LABELS_FILE}. Review the diff.")


class Download(BaseModel):
    """Download every pinned label as SPL XML and update data/manifest.json."""

    only: list[str] = Field(
        default_factory=list, description="Slugs to download, e.g. eliquis,keytruda."
    )

    async def cli_cmd(self) -> None:
        settings = get_settings()
        async with _client() as client:
            manifest = await download_labels(
                load_catalog(), settings, client, only=frozenset(self.only)
            )
        print(f"{len(manifest.entries)} labels in {settings.manifest_path}")


class Refresh(BaseModel):
    """Find labels with a newer published version; with --apply, download and re-index just those."""

    apply: bool = Field(
        default=False,
        description="Download the newer versions and re-embed them (costs Cohere calls).",
    )

    async def cli_cmd(self) -> None:
        settings = get_settings()
        catalog = load_catalog()
        manifest = Manifest.load(settings.manifest_path)
        if settings.uses_openfda_source:
            source_name = "openFDA"
            source = OpenFdaClient(
                settings.openfda_base_url,
                timeout_seconds=settings.http_timeout_seconds,
            )
        else:
            source_name = "DailyMed"
            source = _client()
        async with source:
            results = await check_freshness(
                catalog,
                manifest,
                source,
                concurrency=settings.download_concurrency,
            )
        for r in sorted(results, key=lambda r: (r.status != Freshness.CURRENT, r.slug)):
            if r.status is Freshness.CURRENT:
                continue
            latest = (
                f"v{r.latest.version} ({r.latest.effective_date})"
                if r.latest is not None
                else "not found"
            )
            have = f"v{r.have}" if r.have is not None else "not downloaded"
            print(f"{r.status:8} {r.slug}: have {have}, {source_name} has {latest}")
        todo = sorted(r.slug for r in results if r.needs_download)
        current = sum(r.status is Freshness.CURRENT for r in results)
        print(f"{current} current, {len(todo)} to download, per {source_name}.")
        if not todo or not self.apply:
            if todo:
                print("Run `drug-rag refresh --apply` to download and re-index them.")
            return
        # fail on a missing key before downloading
        embedder = wiring.cohere_embedder(settings)
        async with _client() as client:
            manifest = await download_labels(
                catalog, settings, client, only=frozenset(todo)
            )
        report = await ingest(
            catalog,
            manifest,
            settings,
            embedder,
            wiring.chroma_store(settings),
            only=frozenset(todo),
        )
        print(
            f"Re-embedded {sum(report.embedded.values())} chunks from "
            f"{len(report.embedded)} labels."
        )
        print(_keyword_line(report.keyword_chunks))


def _keyword_line(chunks: int | None) -> str:
    if chunks is None:
        return "BM25 keyword index already current."
    return f"Rebuilt the BM25 keyword index over {chunks} chunks."


class Ingest(BaseModel):
    """Embed the downloaded labels into the Chroma index, rebuild the BM25 index, then check both."""

    only: list[str] = Field(
        default_factory=list, description="Slugs to index; skips the full check."
    )
    dry_run: bool = Field(
        default=False, description="Parse and chunk only. No key, no cost."
    )
    rebuild: bool = Field(
        default=False, description="Delete the collection first (new embedding model)."
    )

    async def cli_cmd(self) -> None:
        settings = get_settings()
        catalog = load_catalog()
        manifest = Manifest.load(settings.manifest_path)
        only = frozenset(self.only)
        if self.dry_run:
            report = plan(catalog, manifest, settings, only=only)
            total = sum(report.planned.values())
            print(f"{len(report.planned)} labels, {total} chunks would be embedded.")
            return
        report = await ingest(
            catalog,
            manifest,
            settings,
            wiring.cohere_embedder(settings),
            wiring.chroma_store(settings, rebuild=self.rebuild),
            only=only,
        )
        print(
            f"Embedded {sum(report.embedded.values())} chunks from "
            f"{len(report.embedded)} labels; {len(report.skipped)} unchanged."
        )
        print(_keyword_line(report.keyword_chunks))


def render_clarification(clarification: Clarification) -> str:
    """The question, then each option with the flags that pick it."""
    lines = [clarification.question]
    for option in clarification.options:
        flags = []
        if option.drug is not None:
            flags.append(f"--drug {option.drug!r}")
        if option.indication is not None:
            flags.append(f"--indication {option.indication!r}")
        lines.append(f"- {option.label}  ({' '.join(flags)})")
    if not clarification.options:
        lines.append("Ask again with the drug's name in the question, or use --drug.")
    return "\n".join(lines)


class Search(BaseModel):
    """Show the label chunks closest to a question. Retrieval only, no answer."""

    question: CliPositionalArg[str]
    k: int = Field(default=5, ge=1, le=50)
    drug: str | None = Field(
        default=None, description="Only this drug, brand or generic, e.g. Eliquis."
    )
    indication: str | None = Field(
        default=None, description="What the drug is for, from a clarification."
    )

    async def cli_cmd(self) -> None:
        settings = get_settings()
        result = await wiring.retriever(settings, k=self.k)(
            Question(text=self.question, drug=self.drug, indication=self.indication)
        )
        if result.clarification is not None:
            print(render_clarification(result.clarification))
            return
        if result.searched_for:
            print(f"Searched for: {', '.join(result.searched_for)}")
        if result.drug_filter:
            print(f"Searching only: {', '.join(result.drug_filter)}")
        if result.section_filter is not None:
            sections = ", ".join(result.section_filter) or "none"
            print(f"Sections: {sections}, plus boxed warnings")
        if result.unindexed and not result.hits:
            print("Not searched: the question names only drugs that aren't indexed.")
        if len(result.search_texts) > 1:
            how = "planned" if result.planned else "one per drug"
            print(f"Searches ({how}):")
            for text in result.search_texts:
                print(f"  - {text}")
        for retry in result.retries:
            outcome = "found a closer match" if retry.rescued else "still weak"
            print(
                f"Retried {', '.join(retry.slugs) or 'all labels'} "
                f"({retry.reason}, {retry.candidates} candidates): {outcome}"
            )
        if result.abstained:
            print("Nothing returned: every search was below the floor after its retry.")
        if result.not_found:
            print(f"Not found: {', '.join(result.not_found)}")
        for rank, hit in enumerate(result.hits, start=1):
            m = hit.metadata
            heading = hit.text.split("\n", 1)[0]
            found_by = (
                "vector + BM25"
                if hit.distance is not None and hit.keyword_score is not None
                else "BM25 only"
                if hit.distance is None
                else "vector only"
            )
            score = (
                f"relevance {hit.rerank_score:.3f}"
                if hit.rerank_score is not None
                else f"fused {hit.fused_score:.4f}"
            )
            score = f"{score}, {found_by}"
            print(f"{rank}. {heading}  ({score})")
            print(f"   {m.slug} set {m.set_id} v{m.version}, {m.effective_date}")


class EvalProblemsError(RuntimeError):
    """An eval dataset check or suite failed."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n- ".join(["eval problems:", *problems]))


class EvalsCheck(BaseModel):
    """Check every eval case offline: known drugs and, with labels downloaded, real sections."""

    async def cli_cmd(self) -> None:
        settings = get_settings()
        manifest = Manifest.load(settings.manifest_path)
        cases = load_cases(HANDWRITTEN, GENERATED)
        problems = check_cases(
            cases, load_catalog(), manifest=manifest, settings=settings
        )
        if problems:
            raise EvalProblemsError(problems)
        print(f"{len(cases.cases)} cases OK ({len(manifest.entries)} labels on disk).")


class EvalsGenerate(BaseModel):
    """Rebuild evals/datasets/generated.yaml from the downloaded labels."""

    async def cli_cmd(self) -> None:
        settings = get_settings()
        manifest = Manifest.load(settings.manifest_path)
        if not manifest.entries:
            raise EvalProblemsError(["no labels downloaded; run `drug-rag download`"])
        dataset = generate_cases(manifest, settings)
        save_dataset(dataset, GENERATED.stem)
        print(f"Wrote {len(dataset.cases)} cases to {GENERATED}.")


class EvalsRun(BaseModel):
    """Run a suite against the real index and fail below evals/thresholds.toml."""

    suite: Suite = Suite.SAFETY
    max_concurrency: int = Field(default=4, ge=1, le=16)

    repeat: int = Field(default=3, ge=1, le=10, description="Runs per answer case.")

    async def cli_cmd(self) -> None:
        settings = get_settings()
        thresholds = Thresholds.load(THRESHOLDS).for_suite(self.suite)
        if self.suite is Suite.ANSWERS:
            answers = await run_answer_suite(
                load_answer_cases(),
                wiring.answerer(settings),
                repeat=self.repeat,
                max_concurrency=self.max_concurrency,
                progress=True,
            )
            answers.print(include_input=True, include_averages=True)
            problems = failures(answers, thresholds)
            if problems:
                raise EvalProblemsError(problems)
            print("answers suite passed its thresholds.")
            return
        if self.suite is Suite.FAITHFULNESS:
            await self._faithfulness(settings, thresholds)
            return
        report = await run_suite(
            load_cases(HANDWRITTEN, GENERATED),
            self.suite,
            wiring.retriever(settings, k=5),
            max_concurrency=self.max_concurrency,
            progress=True,
        )
        report.print(include_input=True, include_averages=True)
        problems = failures(report, thresholds)
        if problems:
            raise EvalProblemsError(problems)
        print(f"{self.suite} suite passed its thresholds.")

    async def _faithfulness(
        self, settings: Settings, thresholds: dict[str, float]
    ) -> None:
        cases = faithfulness_cases(
            load_answer_cases(), load_cases(HANDWRITTEN, GENERATED)
        )
        report = await run_faithfulness_suite(
            cases,
            wiring.answerer(settings),
            wiring.anthropic_model(settings, settings.judge_model),
            max_concurrency=self.max_concurrency,
            progress=True,
        )
        report.print(include_input=True, include_averages=True, include_reasons=True)
        problems = _calibration_problems(settings.judge_model)
        if problems:
            print(
                f"faithfulness is reported, not gated: {CALIBRATION.name} can't gate "
                f"because {'; '.join(problems)}."
            )
            return
        problems = failures(report, thresholds)
        if problems:
            raise EvalProblemsError(problems)
        print("faithfulness suite passed its thresholds.")


def _calibration_problems(judge_model: str) -> list[str]:
    calibration = Calibration.load()
    if calibration is None:
        return ["the judge hasn't been calibrated"]
    if not LABELS.exists():
        return [f"{LABELS.name} is missing"]
    return calibration.gate_problems(judge_model, labels_sha256())


class EvalsFloor(BaseModel):
    """Suggest DRUG_RAG_MIN_RERANK_SCORE from the eval questions (paid Cohere calls only)."""

    max_false_abstain: float = Field(
        default=DEFAULT_MAX_FALSE_ABSTAIN,
        ge=0.0,
        lt=1.0,
        description="Share of answerable questions the floor may refuse.",
    )
    max_concurrency: int = Field(default=4, ge=1, le=16)

    async def cli_cmd(self) -> None:
        settings = get_settings()
        if settings.skips_rerank:
            raise EvalProblemsError(
                ["the floor needs rerank scores; unset DRUG_RAG_SKIPS_RERANK"]
            )
        points = [
            FloorPoint(c.inputs, should_refuse=False)
            for c in load_cases(HANDWRITTEN, GENERATED).cases
        ] + [
            FloorPoint(c.inputs, should_refuse=c.metadata.should_refuse)
            for c in load_answer_cases().cases
            if c.metadata is not None
        ]
        scored = await top_scores(
            points,
            wiring.retriever(settings, k=settings.answer_passages, calibrating=True),
            max_concurrency=self.max_concurrency,
        )
        suggestion = suggest_floor(scored, max_false_abstain=self.max_false_abstain)
        print(suggestion.summary())
        print(
            f"To use it, set DRUG_RAG_MIN_RERANK_SCORE={suggestion.floor:.3f} in .env."
        )


class EvalsSampleFaithfulness(BaseModel):
    """Answer real questions, one kind of question in turn, and write them for a person to label."""

    n: int = Field(
        default=MIN_LABELS + 6,
        ge=1,
        le=200,
        description=f"Answers to collect: {MIN_LABELS} for the gate plus a few to drop.",
    )
    seed: int = Field(default=0, description="Which questions of each kind come first.")
    overwrite: bool = Field(
        default=False, description="Replace an existing labels file, labels and all."
    )

    async def cli_cmd(self) -> None:
        if LABELS.exists() and not self.overwrite:
            raise EvalProblemsError(
                [f"{LABELS} exists; pass --overwrite to replace it and its labels"]
            )
        answerer = wiring.answerer(get_settings())
        cases = faithfulness_cases(
            load_answer_cases(), load_cases(HANDWRITTEN, GENERATED)
        )
        sample = await sample_labels(cases, answerer.answer, n=self.n, seed=self.seed)
        save_labels(sample.labels)
        mix = Counter(item.kind for item in sample.labels)
        print(f"Wrote {len(sample.labels)} answers to {LABELS}.")
        print("By kind: " + ", ".join(f"{k} {n}" for k, n in sorted(mix.items())))
        if sample.refused:
            refused = ", ".join(f"{k} {n}" for k, n in sorted(sample.refused.items()))
            print(f"Refused, so left out: {refused}.")
        print("Next: `drug-rag evals label`, then `drug-rag evals calibrate`.")


class EvalsLabel(BaseModel):
    """Label the sampled answers at the keyboard; saves after each one, so you can stop any time."""

    revisit: bool = Field(
        default=False,
        description="Show answers that already have a label too, to change them.",
    )

    def cli_cmd(self) -> None:
        if not LABELS.exists():
            raise EvalProblemsError(
                [f"no {LABELS.name}; run `drug-rag evals sample-faithfulness` first"]
            )
        label_answers(
            LABELS,
            input,
            print,
            matcher=DrugMatcher(load_catalog()),
            revisits_labeled=self.revisit,
        )


class EvalsCalibrate(BaseModel):
    """Run the faithfulness judge on the hand labels and record how often it agrees."""

    async def cli_cmd(self) -> None:
        if not LABELS.exists():
            raise EvalProblemsError(
                [
                    f"no {LABELS.name}; run `drug-rag evals sample-faithfulness` and label it"
                ]
            )
        settings = get_settings()
        result = await calibrate(
            load_labels(),
            Judge(wiring.anthropic_model(settings, settings.judge_model)),
            judge_model=settings.judge_model,
            labels_sha=labels_sha256(),
        )
        result.save()
        problems = result.gate_problems(settings.judge_model, result.labels_sha256)
        verdict = "gates" if not problems else f"doesn't gate: {'; '.join(problems)}"
        print(
            f"Judge {settings.judge_model} agreed on {result.agreed} of {result.total}; "
            f"faithfulness {verdict}. Wrote {CALIBRATION}."
        )
        for question in result.disagreements:
            print(f"- disagreed: {question}")


def render_answer(answer: Answer | Clarification) -> str:
    """The answer with [n] after each sentence, then each source with its quote."""
    if isinstance(answer, Clarification):
        return render_clarification(answer)
    searched = (
        [f"Searched for: {', '.join(answer.searched_for)}", ""]
        if answer.searched_for
        else []
    )
    if answer.refused:
        return "\n".join([*searched, answer.text])
    numbers = {c: n for n, c in enumerate(answer.citations, start=1)}
    lines = searched + [
        " ".join([s.text, *(f"[{numbers[c]}]" for c in s.citations)])
        for s in answer.sentences
    ]
    lines += ["", FOOTER, ""]
    for c, n in numbers.items():
        lines.append(
            f"[{n}] {c.brand}: {c.section} (set {c.set_id} v{c.version}, "
            f"effective {c.effective_date}) {c.dailymed_url}"
        )
        lines += [f"    {line}" for line in c.quote.splitlines()]
    return "\n".join(lines)


class Ask(BaseModel):
    """Answer a question from the labels, with citations. Not medical advice."""

    question: CliPositionalArg[str]
    drug: str | None = Field(
        default=None, description="Only this drug, brand or generic, e.g. Eliquis."
    )
    indication: str | None = Field(
        default=None, description="What the drug is for, from a clarification."
    )

    async def cli_cmd(self) -> None:
        answer = await wiring.answerer(get_settings())(
            Question(text=self.question, drug=self.drug, indication=self.indication)
        )
        print(render_answer(answer))


class Serve(BaseModel):
    """Run the HTTP API: POST /ask and GET /labels. No auth; each /ask costs money."""

    host: str = Field(
        default="127.0.0.1",
        description="Address to listen on. Keep it local unless something in front adds auth.",
    )
    port: int = Field(default=8000, ge=1, le=65535)

    async def cli_cmd(self) -> None:
        import uvicorn

        from drug_rag.api import build_app

        config = uvicorn.Config(
            build_app(get_settings()),
            host=self.host,
            port=self.port,
            log_config=None,  # keep structlog's handlers
        )
        await uvicorn.Server(config).serve()


class Evals(BaseModel):
    """Retrieval, safety, answer and faithfulness evals (Pydantic Evals)."""

    check: CliSubCommand[EvalsCheck]
    generate: CliSubCommand[EvalsGenerate]
    run: CliSubCommand[EvalsRun]
    sample_faithfulness: CliSubCommand[EvalsSampleFaithfulness]
    label: CliSubCommand[EvalsLabel]
    calibrate: CliSubCommand[EvalsCalibrate]
    floor: CliSubCommand[EvalsFloor]

    def cli_cmd(self) -> None:
        CliApp.run_subcommand(self)


class DrugRag(BaseSettings):
    """Search and answer questions over FDA prescribing information."""

    model_config = SettingsConfigDict(
        cli_prog_name="drug-rag",
        cli_kebab_case=True,
        cli_implicit_flags=True,
        cli_parse_args=False,
    )

    resolve: CliSubCommand[Resolve]
    download: CliSubCommand[Download]
    refresh: CliSubCommand[Refresh]
    ingest: CliSubCommand[Ingest]
    search: CliSubCommand[Search]
    ask: CliSubCommand[Ask]
    serve: CliSubCommand[Serve]
    evals: CliSubCommand[Evals]

    def cli_cmd(self) -> None:
        CliApp.run_subcommand(self)


def main(argv: list[str] | None = None) -> None:
    settings = get_settings()
    configure_tracing(settings)
    configure_logging(logs_are_json=settings.logs_are_json)
    try:
        CliApp.run(DrugRag, cli_args=sys.argv[1:] if argv is None else argv)
    except (
        UnpinnedLabelsError,
        SetIdMismatchError,
        KeyError,
        wiring.MissingApiKeyError,
        UnknownDrugError,
        MissingLabelsError,
        LabelFileChangedError,
        DuplicateChunkIdError,
        IncompleteIndexError,
        EmbeddingModelMismatchError,
        KeywordIndexMissingError,
        EvalProblemsError,
        UnlabeledError,
    ) as exc:
        log.error("command_failed", error=str(exc))
        raise SystemExit(1) from exc
