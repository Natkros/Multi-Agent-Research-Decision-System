"""Retrieval benchmark: document question answering over a fixed corpus.

Measures only whether `app/retrieval/` surfaces the right document and the
answer text; no LLM is involved. The 103-question dataset comes from the
`multimodal-rag-platform` project. Its `expected_chunks` ids belong to that
project's chunker, so scoring uses document names and answer substrings.
"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path

from pydantic import BaseModel

from app.retrieval.hybrid_retrieval import HybridRetriever
from app.retrieval.ingestion import DocumentMetadata, IngestionPipeline
from app.retrieval.reranking import Reranker

_SUPPORTED = {".md", ".txt", ".html", ".pdf", ".docx"}
_RERANK_CANDIDATES = 20


class RetrievalQuestion(BaseModel):
    id: str
    question: str
    expected_documents: list[str]
    expected_answer_substrings: list[str]
    difficulty: str
    query_type: str


class QuestionScore(BaseModel):
    id: str
    query_type: str
    hit: bool                       # any expected document retrieved
    document_recall: float          # fraction of expected documents retrieved
    reciprocal_rank: float          # of the first expected document
    answer_coverage: float | None   # fraction of expected substrings retrieved


class RetrievalReport(BaseModel):
    top_k: int
    total_questions: int
    scored: int
    no_target: int                  # unanswerable/ambiguous: nothing to retrieve
    unreadable_source: int          # needs a document this loader can't read
    hit_rate: float | None
    document_recall: float | None
    mrr: float | None
    answer_coverage: float | None
    full_answer_rate: float | None  # every expected substring retrieved
    results: list[QuestionScore]


def load_questions(path: Path) -> list[RetrievalQuestion]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [RetrievalQuestion.model_validate_json(line) for line in lines if line.strip()]


class _TextOnly(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip -= 1
        elif tag in ("p", "li", "tr", "h1", "h2", "h3", "div"):
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def extract_text(path: Path) -> str:
    """Plain text of one document. PDF and DOCX need the `eval` extra."""
    suffix = path.suffix.lower()
    if suffix in (".md", ".txt"):
        return path.read_text(encoding="utf-8", errors="replace")
    if suffix == ".html":
        parser = _TextOnly()
        parser.feed(path.read_text(encoding="utf-8"))
        return "".join(parser.parts)
    if suffix == ".pdf":
        from pypdf import PdfReader

        return "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
    if suffix == ".docx":
        from docx import Document
        from docx.table import Table

        blocks: list[str] = []
        for block in Document(str(path)).iter_inner_content():
            if isinstance(block, Table):
                blocks.extend(" | ".join(c.text for c in row.cells) for row in block.rows)
            else:
                blocks.append(block.text)
        return "\n".join(blocks)
    return ""


def _document_name(path: Path) -> str:
    """The committed corpus stores `policy.docx` as `policy.docx.txt`."""
    stem = Path(path.name)
    if stem.suffix == ".txt" and Path(stem.stem).suffix.lower() in _SUPPORTED:
        return stem.stem
    return path.name


def load_corpus(directory: Path) -> dict[str, str]:
    """`{document name: text}` for every readable, non-empty document."""
    corpus: dict[str, str] = {}
    for path in sorted(directory.iterdir()):
        if path.suffix.lower() not in _SUPPORTED:
            continue
        text = extract_text(path)
        if text.strip():
            corpus[_document_name(path)] = text
    return corpus


async def ingest_corpus(pipeline: IngestionPipeline, corpus: dict[str, str]) -> int:
    chunks = 0
    for name, text in corpus.items():
        metadata = DocumentMetadata(document_id=name, source=name, title=name)
        chunks += len(await pipeline.ingest_document(text, metadata))
    return chunks


def _normalize(text: str) -> str:
    return " ".join(text.lower().split())


def score_question(question: RetrievalQuestion, chunks: list[tuple[str, str]]) -> QuestionScore:
    """Score ranked `(document name, chunk text)` pairs for one question."""
    expected = set(question.expected_documents)
    documents = [name for name, _ in chunks]
    first = next((rank for rank, name in enumerate(documents, 1) if name in expected), None)
    haystack = _normalize(" ".join(text for _, text in chunks))
    wanted = question.expected_answer_substrings
    return QuestionScore(
        id=question.id,
        query_type=question.query_type,
        hit=first is not None,
        document_recall=len(expected & set(documents)) / len(expected),
        reciprocal_rank=1 / first if first else 0.0,
        answer_coverage=(
            sum(_normalize(s) in haystack for s in wanted) / len(wanted) if wanted else None
        ),
    )


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


async def run_retrieval_benchmark(
    questions: list[RetrievalQuestion],
    *,
    retriever: HybridRetriever,
    available: set[str],
    top_k: int,
    reranker: Reranker | None = None,
) -> RetrievalReport:
    results: list[QuestionScore] = []
    no_target = unreadable = 0
    for question in questions:
        if not question.expected_documents:
            no_target += 1
            continue
        if not set(question.expected_documents) <= available:
            unreadable += 1
            continue
        if reranker is None:
            hits = await retriever.search(question.question, top_k=top_k)
        else:
            candidates = await retriever.search(question.question, top_k=_RERANK_CANDIDATES)
            hits = await reranker.rerank(question.question, candidates, top_k=top_k)
        chunks = [(h.record.metadata.document_id, h.record.text) for h in hits]
        results.append(score_question(question, chunks))

    coverage = [r.answer_coverage for r in results if r.answer_coverage is not None]
    return RetrievalReport(
        top_k=top_k,
        total_questions=len(questions),
        scored=len(results),
        no_target=no_target,
        unreadable_source=unreadable,
        hit_rate=_mean([float(r.hit) for r in results]),
        document_recall=_mean([r.document_recall for r in results]),
        mrr=_mean([r.reciprocal_rank for r in results]),
        answer_coverage=_mean(coverage),
        full_answer_rate=_mean([float(c == 1.0) for c in coverage]),
        results=results,
    )
