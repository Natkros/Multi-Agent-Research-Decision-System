"""The 103-question retrieval benchmark: scoring rules plus a keyword-search
regression floor on the committed corpus. Offline and deterministic: BM25
only, so no embedding model is downloaded.
"""

from __future__ import annotations

from pathlib import Path

from app.evaluation.retrieval_benchmark import (
    RetrievalQuestion,
    ingest_corpus,
    load_corpus,
    load_questions,
    run_retrieval_benchmark,
    score_question,
)
from app.retrieval.embeddings import LocalEmbeddingProvider
from app.retrieval.hybrid_retrieval import HybridRetriever, KeywordIndex
from app.retrieval.ingestion import IngestionPipeline
from app.retrieval.vector_store import InMemoryVectorStore

DATA = Path(__file__).resolve().parent.parent / "evaluation_data" / "retrieval"


def test_score_question_ranks_documents_and_answer_text() -> None:
    question = RetrievalQuestion(
        id="q", question="?", expected_documents=["a.md", "b.md"],
        expected_answer_substrings=["Three (3) days", "21 days"],
        difficulty="easy", query_type="factual",
    )

    score = score_question(question, [("z.md", "noise"), ("a.md", "up to three (3)\ndays")])

    assert score.hit
    assert score.document_recall == 0.5
    assert score.reciprocal_rank == 0.5
    assert score.answer_coverage == 0.5


async def test_keyword_retrieval_floor_on_committed_corpus() -> None:
    questions = load_questions(DATA / "qa_dataset.jsonl")
    corpus = load_corpus(DATA / "corpus")
    store, keywords = InMemoryVectorStore(), KeywordIndex()
    embeddings = LocalEmbeddingProvider()
    pipeline = IngestionPipeline(
        embeddings=embeddings, vector_store=store, keyword_index=keywords
    )
    await ingest_corpus(pipeline, corpus)
    retriever = HybridRetriever(
        vector_store=store, embeddings=embeddings, keyword_index=keywords, alpha=0.0
    )

    report = await run_retrieval_benchmark(
        questions, retriever=retriever, available=set(corpus), top_k=3
    )

    assert report.total_questions == 103
    assert report.scored + report.no_target + report.unreadable_source == 103
    assert report.scored >= 80
    assert report.hit_rate is not None and report.hit_rate >= 0.95
    assert report.answer_coverage is not None and report.answer_coverage >= 0.90
