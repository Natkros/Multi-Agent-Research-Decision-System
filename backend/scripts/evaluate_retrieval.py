#!/usr/bin/env python
"""CLI: score retrieval on the 103-question dataset, comparing configurations.

    python scripts/evaluate_retrieval.py
    python scripts/evaluate_retrieval.py --embeddings sentence-transformers
    python scripts/evaluate_retrieval.py --corpus-dir <folder of documents>

The default corpus is the committed text copy under
`evaluation_data/retrieval/corpus`, which covers part of the dataset.
Questions whose documents are absent are reported, never counted as passes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.agents.researcher import MAX_KB_RESULTS_PER_QUESTION  # noqa: E402
from app.config.settings import get_settings  # noqa: E402
from app.evaluation.retrieval_benchmark import (  # noqa: E402
    ingest_corpus,
    load_corpus,
    load_questions,
    run_retrieval_benchmark,
)
from app.retrieval.chunking import ChunkConfig  # noqa: E402
from app.retrieval.embeddings import get_embedding_provider  # noqa: E402
from app.retrieval.hybrid_retrieval import HybridRetriever, KeywordIndex  # noqa: E402
from app.retrieval.ingestion import IngestionPipeline  # noqa: E402
from app.retrieval.reranking import get_reranker  # noqa: E402
from app.retrieval.vector_store import InMemoryVectorStore  # noqa: E402

DATA = BACKEND / "evaluation_data" / "retrieval"


async def _run(args: argparse.Namespace) -> None:
    settings = get_settings().model_copy(update={"embedding_provider": args.embeddings})
    questions = load_questions(DATA / "qa_dataset.jsonl")
    corpus = load_corpus(args.corpus_dir)

    embeddings = get_embedding_provider(settings)
    store, keywords = InMemoryVectorStore(), KeywordIndex()
    chunk_config = ChunkConfig(chunk_size=settings.chunk_size, chunk_overlap=settings.chunk_overlap)
    pipeline = IngestionPipeline(
        embeddings=embeddings, vector_store=store, keyword_index=keywords, chunk_config=chunk_config
    )
    chunks = await ingest_corpus(pipeline, corpus)
    print(f"{len(corpus)} documents, {chunks} chunks, embeddings={args.embeddings}")

    reranker = get_reranker(settings)
    configs = [
        ("keyword only", 0.0, None),
        ("semantic only", 1.0, None),
        ("hybrid (as the app runs)", settings.hybrid_retrieval_alpha, None),
        ("hybrid + reranker", settings.hybrid_retrieval_alpha, reranker),
    ]
    top_ks = sorted({MAX_KB_RESULTS_PER_QUESTION, args.top_k})
    output: dict[str, object] = {"embeddings": args.embeddings, "documents": sorted(corpus)}
    for top_k in top_ks:
        print(f"\ntop_k={top_k}")
        print(f"{'configuration':<26}{'scored':>7}{'hit':>7}{'recall':>8}{'MRR':>7}{'answer':>8}{'full':>7}")
        for label, alpha, rerank in configs:
            retriever = HybridRetriever(
                vector_store=store, embeddings=embeddings, keyword_index=keywords, alpha=alpha
            )
            report = await run_retrieval_benchmark(
                questions, retriever=retriever, available=set(corpus), top_k=top_k, reranker=rerank
            )
            values = (report.hit_rate, report.document_recall, report.mrr,
                      report.answer_coverage, report.full_answer_rate)
            cells = ["-" if v is None else f"{v:.2f}" for v in values]
            print(f"{label:<26}{report.scored:>7}{cells[0]:>7}{cells[1]:>8}{cells[2]:>7}"
                  f"{cells[3]:>8}{cells[4]:>7}")
            output[f"top{top_k}:{label}"] = report.model_dump(mode="json")
    print(
        f"\nof {report.total_questions} questions: {report.scored} scored, "
        f"{report.no_target} have no target document, "
        f"{report.unreadable_source} need a document that is missing or unreadable"
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(f"wrote {args.output}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus-dir", type=Path, default=DATA / "corpus")
    parser.add_argument(
        "--embeddings", choices=["local", "sentence-transformers"],
        default=get_settings().embedding_provider,
    )
    parser.add_argument("--top-k", type=int, default=5, help="Also report at this depth")
    parser.add_argument("--output", type=Path, default=Path("evaluation_reports/retrieval.json"))
    asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    main()
