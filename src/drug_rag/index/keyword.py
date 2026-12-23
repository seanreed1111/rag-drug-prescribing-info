"""Keyword search: a ``KeywordIndex`` Protocol and the BM25 implementation (bm25s).

Vector search finds passages that mean the same thing as the question. It is weak
at exact strings: a dose ("2.5 mg"), a section number ("5.1"), a lab value or a
rare drug name can rank below passages that are merely about the same topic. BM25
scores passages by the question's exact words, weighted by how rare each word is,
so it catches those. ``drug_rag.index.search`` runs both and fuses the two lists.

The index is built at the end of every ``drug-rag ingest`` from the chunks in the
Chroma collection, so the two always hold the same chunks, and saved in
``Settings.bm25_dir`` inside the Chroma folder. ``digest`` is a hash of every chunk
id and text, which the completeness check compares with Chroma's.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import bm25s
import numpy as np

from drug_rag.index.store import SectionFilter, text_sha256
from drug_rag.parse.chunk import Chunk, ChunkMetadata
from drug_rag.parse.spl import SectionKind

TOKENIZER_VERSION = 1
"""Bump when ``tokenize`` changes, so an index built with the old rules fails to load."""

_CHUNKS_FILE = "chunks.json"
_META_FILE = "drug_rag.json"

# Question words and glue that carry no meaning on their own. BM25 scores words one
# at a time, so these only add noise. The list is short on purpose: words like
# "not", "with" and "after" stay, since a label's wording can hinge on them.
STOPWORDS = frozenset(
    """
    a an and are as at be been but by can could do does for from had has have how
    i if in into is it its me my of on or our should so than that the their them
    then there these they this those to was we were what when where which while who
    why will would you your
    """.split()
)

_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}\b)")
# A number with an optional decimal part, or a run of letters. "10mg" becomes
# "10", "mg"; "2.5" and section numbers like "5.1" stay whole; "sacubitril/valsartan"
# becomes two names; "®" and other symbols drop out.
_TOKEN = re.compile(r"\d+(?:\.\d+)*|[^\W\d_]+")
_SYNONYMS = {"µg": "mcg", "μg": "mcg", "ug": "mcg"}


def tokenize(text: str) -> list[str]:
    """Lowercase words and numbers, with stopwords dropped and micrograms spelled one way.

    No stemming: a stemmer would cut drug names ("lisinopril" is safe, but "Ozempic"
    and many generics end in letters that look like suffixes), and the vector side
    already matches word forms.
    """
    words = _TOKEN.findall(_THOUSANDS.sub("", text.lower()))
    return [_SYNONYMS.get(w, w) for w in words if w not in STOPWORDS]


def index_digest(chunks: Iterable[tuple[str, str]]) -> str:
    """One hash of every (chunk id, text sha256) pair, in id order."""
    h = hashlib.sha256()
    for chunk_id, sha in sorted(chunks):
        h.update(f"{chunk_id}\t{sha}\n".encode())
    return h.hexdigest()


@dataclass(frozen=True)
class KeywordHit:
    id: str
    text: str
    metadata: ChunkMetadata
    score: float


class KeywordIndex(Protocol):
    @property
    def digest(self) -> str: ...

    def query(
        self,
        text: str,
        *,
        k: int,
        slugs: Sequence[str] | None = None,
        sections: SectionFilter | None = None,
    ) -> list[KeywordHit]: ...


class KeywordIndexMissingError(RuntimeError):
    """No usable keyword index on disk; ``drug-rag ingest`` builds it."""


class Bm25Index:
    """BM25 over every indexed chunk, with the same drug and section filters as Chroma."""

    def __init__(self, model: bm25s.BM25, chunks: Sequence[Chunk]) -> None:
        self._model = model
        self._chunks = list(chunks)
        self._slugs = np.array([c.metadata.slug for c in self._chunks])
        self._vocab = set(model.vocab_dict) if model.vocab_dict else set()
        self._digest = index_digest((c.id, text_sha256(c.text)) for c in self._chunks)

    @classmethod
    def build(cls, chunks: Sequence[Chunk]) -> Bm25Index:
        if not chunks:
            raise ValueError("can't build a keyword index with no chunks")
        model = bm25s.BM25()
        model.index([tokenize(c.text) for c in chunks], show_progress=False)
        return cls(model, chunks)

    @property
    def digest(self) -> str:
        return self._digest

    def __len__(self) -> int:
        return len(self._chunks)

    def save(self, path: Path) -> None:
        """Write the index to ``path``, replacing what's there only once it's all written."""
        staging = path.with_name(f"{path.name}.tmp")
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        self._model.save(staging, show_progress=False)
        (staging / _CHUNKS_FILE).write_text(
            json.dumps([c.model_dump(mode="json") for c in self._chunks])
        )
        (staging / _META_FILE).write_text(
            json.dumps(
                {
                    "tokenizer_version": TOKENIZER_VERSION,
                    "digest": self._digest,
                    "chunks": len(self._chunks),
                }
            )
        )
        if path.exists():
            shutil.rmtree(path)
        staging.rename(path)

    @classmethod
    def load(cls, path: Path) -> Bm25Index:
        meta_file = path / _META_FILE
        if not meta_file.exists():
            raise KeywordIndexMissingError(
                f"no keyword index in {path}; run `drug-rag ingest` (unchanged labels "
                "aren't embedded again, so this costs nothing)"
            )
        meta = json.loads(meta_file.read_text())
        if meta.get("tokenizer_version") != TOKENIZER_VERSION:
            raise KeywordIndexMissingError(
                f"keyword index in {path} was built with tokenizer "
                f"{meta.get('tokenizer_version')}, not {TOKENIZER_VERSION}; run "
                "`drug-rag ingest`"
            )
        model = bm25s.BM25.load(path, show_progress=False, verbosity=0)
        chunks = [
            Chunk.model_validate(c)
            for c in json.loads((path / _CHUNKS_FILE).read_text())
        ]
        index = cls(model, chunks)
        if index.digest != meta.get("digest"):
            raise KeywordIndexMissingError(
                f"keyword index in {path} is damaged; run `drug-rag ingest`"
            )
        return index

    def _mask(
        self, slugs: Sequence[str] | None, sections: SectionFilter | None
    ) -> np.ndarray:
        """Which chunks a search may return; the same rules as ``ChromaStore.query``."""
        mask = (
            np.isin(self._slugs, list(slugs))
            if slugs is not None and len(slugs) > 0
            else np.ones(len(self._chunks), dtype=bool)
        )
        if sections is None:
            return mask
        in_labels = [c for c, ok in zip(self._chunks, mask, strict=True) if ok]
        numbers = {
            c.metadata.section_number
            for c in in_labels
            if sections.matches(c.metadata.section_number)
        }
        if not numbers and sections.prefixes:
            return mask  # a filter that matches no section is dropped, as in Chroma
        keep = np.array(
            [
                c.metadata.section_number in numbers
                or c.metadata.kind is SectionKind.BOXED_WARNING
                for c in self._chunks
            ]
        )
        return mask & keep

    def query(
        self,
        text: str,
        *,
        k: int,
        slugs: Sequence[str] | None = None,
        sections: SectionFilter | None = None,
    ) -> list[KeywordHit]:
        """Up to k chunks that share a word with ``text``, best BM25 score first."""
        tokens = [t for t in tokenize(text) if t in self._vocab]
        if not tokens or k < 1:
            return []
        mask = self._mask(slugs, sections)
        scores = np.asarray(self._model.get_scores(tokens), dtype=float)
        scores = np.where(mask, scores, 0.0)
        order = np.argsort(-scores, kind="stable")[:k]
        return [
            KeywordHit(
                id=self._chunks[i].id,
                text=self._chunks[i].text,
                metadata=self._chunks[i].metadata,
                score=float(scores[i]),
            )
            for i in order
            if scores[i] > 0
        ]
