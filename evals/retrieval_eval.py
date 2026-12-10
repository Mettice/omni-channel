"""
Retrieval eval for the knowledge base (design 3, step 4).

Scores the REAL retriever on evals/kb/<domain>_questions.jsonl:
  - hit@k : an expected source is among the top-k passages (answerable + follow-ups)
  - MRR   : 1 / rank of the first expected source (0 if not in top-k)
  - gate  : the "I don't know" threshold. Swept on the TUNE split only; the
            chosen value is then reported once on the HOLDOUT split.

Variants compared, so each design choice is measured rather than assumed:
  - bge query prefix on / off
  - follow-ups with / without the previous user message in the search query

Runs fully offline against an in-memory index (same cosine math as pgvector;
checked equal on the real database in step 3-3).

Usage:
    python evals/retrieval_eval.py                    # local bge-small, fmcg
    python evals/retrieval_eval.py --embedder fake    # smoke test, no model
"""
import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from retell.kb.embedder import FakeEmbedder, LocalEmbedder  # noqa: E402
from retell.kb.ingest import ingest  # noqa: E402
from retell.kb.retriever import Retriever, build_search_query  # noqa: E402
from retell.kb.store import MemoryKBStore  # noqa: E402

K = 4


@dataclass
class Scored:
    id: str
    split: str
    type: str
    expected: list
    best: float        # top similarity, before any gate
    rank: int          # 1-based rank of first expected source in top-k, 0 if missing


def load_questions(domain: str) -> list[dict]:
    path = ROOT / "evals" / "kb" / f"{domain}_questions.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


async def score_all(retriever: Retriever, questions: list[dict], use_previous: bool = True) -> list[Scored]:
    out = []
    for q in questions:
        query = build_search_query(q["question"], q.get("previous") if use_previous else None)
        passages = await retriever.search(query, k=K)
        sources = [p.source for p in passages]
        rank = next((i + 1 for i, s in enumerate(sources) if s in q["expected"]), 0)
        out.append(Scored(q["id"], q["split"], q["type"], q["expected"],
                          passages[0].similarity if passages else 0.0, rank))
    return out


def retrieval_metrics(rows: list[Scored]) -> dict:
    answerable = [r for r in rows if r.expected]
    n = len(answerable) or 1
    return {
        "n": len(answerable),
        "hit@1": sum(r.rank == 1 for r in answerable) / n,
        f"hit@{K}": sum(r.rank > 0 for r in answerable) / n,
        "mrr": sum(1 / r.rank for r in answerable if r.rank) / n,
    }


def gate_metrics(rows: list[Scored], threshold: float) -> dict:
    """
    Correct = answerable question passes the gate, or unanswerable one is stopped.
    'False answer' (unanswerable that passes) is the costly error: it invites a
    hallucination. 'False refusal' only costs a hand-off to a person.
    """
    ans = [r for r in rows if r.expected]
    neg = [r for r in rows if not r.expected]
    passed = lambda r: r.best >= threshold  # noqa: E731
    false_refusals = sum(not passed(r) for r in ans)
    false_answers = sum(passed(r) for r in neg)
    return {
        "threshold": threshold,
        "accuracy": (len(rows) - false_refusals - false_answers) / (len(rows) or 1),
        "false_refusals": false_refusals, "answerable": len(ans),
        "false_answers": false_answers, "unanswerable": len(neg),
    }


def choose_threshold(rows: list[Scored]) -> dict:
    """Best accuracy on these rows; ties go to the middle of the tied range (most margin)."""
    grid = [round(0.30 + i * 0.005, 3) for i in range(int((0.90 - 0.30) / 0.005) + 1)]
    results = [gate_metrics(rows, t) for t in grid]
    best = max(r["accuracy"] for r in results)
    tied = [r for r in results if r["accuracy"] == best]
    return tied[len(tied) // 2] | {"tied_range": (tied[0]["threshold"], tied[-1]["threshold"])}


async def build_retriever(embedder, domain: str) -> Retriever:
    store = MemoryKBStore()
    await ingest(domain, str(ROOT / "docs" / "kb" / domain), embedder, store)
    return Retriever(embedder, store, domain, k=K)


def fmt(m: dict) -> str:
    return f"hit@1 {m['hit@1']:.2f}  hit@{K} {m[f'hit@{K}']:.2f}  MRR {m['mrr']:.2f}  (n={m['n']})"


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--domain", default="fmcg")
    parser.add_argument("--embedder", choices=["local", "fake"], default="local")
    args = parser.parse_args()

    questions = load_questions(args.domain)
    tune = [q for q in questions if q["split"] == "tune"]
    holdout = [q for q in questions if q["split"] == "holdout"]

    if args.embedder == "fake":
        variants = {"fake": FakeEmbedder()}
    else:
        variants = {"bge + prefix": LocalEmbedder(), "bge, no prefix": LocalEmbedder(query_prefix="")}

    print(f"Retrieval eval: {args.domain}, {len(tune)} tune / {len(holdout)} holdout questions, k={K}\n")
    print("== Retrieval on TUNE (choose settings here) ==")
    tuned = {}
    for name, emb in variants.items():
        retriever = await build_retriever(emb, args.domain)
        rows = await score_all(retriever, tune)
        no_prev = await score_all(retriever, [q for q in tune if q["type"] == "followup"], use_previous=False)
        with_prev = [r for r in rows if r.type == "followup"]
        print(f"  {name:16} {fmt(retrieval_metrics(rows))}")
        print(f"  {'':16} follow-ups: hit@{K} with previous message "
              f"{retrieval_metrics(with_prev)[f'hit@{K}']:.2f}, without "
              f"{retrieval_metrics(no_prev)[f'hit@{K}']:.2f}")
        tuned[name] = (retriever, rows)

    # Pick the variant by MRR on tune, then its threshold on tune.
    name = max(tuned, key=lambda n: retrieval_metrics(tuned[n][1])["mrr"])
    retriever, rows = tuned[name]
    gate = choose_threshold(rows)
    print(f"\n== Gate on TUNE ({name}) ==")
    print(f"  chosen threshold {gate['threshold']:.3f} (best accuracy for any value in "
          f"{gate['tied_range'][0]:.3f}-{gate['tied_range'][1]:.3f})")
    print(f"  accuracy {gate['accuracy']:.2f}, false refusals {gate['false_refusals']}/{gate['answerable']}, "
          f"false answers {gate['false_answers']}/{gate['unanswerable']}")
    ans_best = sorted(r.best for r in rows if r.expected)
    neg_best = sorted(r.best for r in rows if not r.expected)
    print(f"  best score, answerable:   min {ans_best[0]:.3f}  median {ans_best[len(ans_best)//2]:.3f}")
    print(f"  best score, unanswerable: max {neg_best[-1]:.3f}  median {neg_best[len(neg_best)//2]:.3f}")

    print(f"\n== HOLDOUT, reported once with the settings above ==")
    hold = await score_all(retriever, holdout)
    hg = gate_metrics(hold, gate["threshold"])
    print(f"  {fmt(retrieval_metrics(hold))}")
    print(f"  gate accuracy {hg['accuracy']:.2f}, false refusals {hg['false_refusals']}/{hg['answerable']}, "
          f"false answers {hg['false_answers']}/{hg['unanswerable']}")

    misses = [r for r in rows + hold if r.expected and r.rank != 1]
    if misses:
        print("\n== Not ranked first (for inspection) ==")
        for r in misses:
            print(f"  {r.id} rank {r.rank or '-'}  best {r.best:.3f}  expected {r.expected[0]}")
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    sys.exit(asyncio.run(main()))
