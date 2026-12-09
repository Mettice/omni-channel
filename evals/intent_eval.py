"""
Intent detection eval.

Scores the REAL detectors in retell/embeddings.py on a labeled dataset:
  - keyword : hybrid detector with semantic switched off
  - semantic: detect_intent_semantic (one best intent above its threshold)
  - hybrid  : detect_intents_hybrid (what production runs)

Then sweeps each intent's semantic threshold to show the precision/recall trade-off.

Usage:
    python evals/intent_eval.py                 # ecommerce
    python evals/intent_eval.py --domain igaming
    python evals/intent_eval.py --dataset ecommerce_holdout
    python evals/intent_eval.py --keyword-only  # offline, no API calls

Embeddings are cached in evals/.cache/ (gitignored), so only the first run
calls the OpenAI embeddings API. Needs OPENAI_API_KEY in .env for that run.
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from retell import config, embeddings  # noqa: E402

EVAL_DIR = Path(__file__).resolve().parent
CACHE_DIR = EVAL_DIR / ".cache"


# ---------- Metrics (pure, unit-tested) ----------

def _ratio(num: int, den: int):
    return num / den if den else None


def score(gold: list[set], pred: list[set], labels: list[str]) -> dict:
    """
    Multi-label scoring. gold/pred are one set of intent names per message.

    Returns per-label and micro-averaged precision/recall/F1 (None when undefined),
    plus false_trigger_rate: share of no-intent messages that triggered anything.
    """
    def prf(tp, fp, fn):
        p, r = _ratio(tp, tp + fp), _ratio(tp, tp + fn)
        f1 = 2 * p * r / (p + r) if p and r else (0.0 if p is not None and r is not None else None)
        return {"precision": p, "recall": r, "f1": f1, "tp": tp, "fp": fp, "fn": fn}

    per_label, totals = {}, [0, 0, 0]
    for label in labels:
        tp = sum(label in g and label in p for g, p in zip(gold, pred))
        fp = sum(label not in g and label in p for g, p in zip(gold, pred))
        fn = sum(label in g and label not in p for g, p in zip(gold, pred))
        per_label[label] = prf(tp, fp, fn)
        totals = [totals[0] + tp, totals[1] + fp, totals[2] + fn]

    negatives = [p for g, p in zip(gold, pred) if not g]
    return {
        "per_label": per_label,
        "micro": prf(*totals),
        "false_trigger_rate": _ratio(sum(bool(p) for p in negatives), len(negatives)),
        "exact_match": _ratio(sum(g == p for g, p in zip(gold, pred)), len(gold)),
    }


# ---------- Embedding cache (so reruns are free and deterministic) ----------

def install_embedding_cache(model: str) -> Path:
    """Wrap the real embedding functions with a disk cache. Fails loudly on API errors."""
    CACHE_DIR.mkdir(exist_ok=True)
    path = CACHE_DIR / f"{model}.json"
    cache = json.loads(path.read_text()) if path.exists() else {}
    orig_batch = embeddings.get_embeddings_batch

    async def cached_batch(texts):
        missing = [t for t in dict.fromkeys(texts) if t not in cache]
        if missing:
            vectors = await orig_batch(missing)
            if not vectors:
                raise RuntimeError("Embedding API failed (is OPENAI_API_KEY set in .env?)")
            cache.update(zip(missing, vectors))
            path.write_text(json.dumps(cache))
        return [cache[t] for t in texts]

    async def cached_one(text):
        return (await cached_batch([text]))[0]

    embeddings.get_embeddings_batch = cached_batch
    embeddings.get_embedding = cached_one
    return path


# ---------- Runner ----------

def load_dataset(name: str) -> list[dict]:
    path = EVAL_DIR / "intents" / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


async def run(domain: str, dataset: str = None, keyword_only: bool = False) -> None:
    config.DOMAIN = domain  # get_intent_patterns() reads this global
    # Keyword and semantic intents, so keyword-only domains (e.g. fmcg) work too
    labels = sorted(set(config.DOMAIN_INTENTS.get(domain, {})) | set(embeddings.INTENT_EXAMPLES.get(domain, {})))
    dataset = dataset or domain
    data = load_dataset(dataset)
    gold = [set(row["expected"]) for row in data]
    texts = [row["text"] for row in data]
    systems = ("keyword",) if keyword_only else ("keyword", "semantic", "hybrid")

    if not keyword_only:
        install_embedding_cache(embeddings.EMBEDDING_MODEL)
        await embeddings.get_embeddings_batch(texts)  # warm the cache in one API call

    real_semantic = embeddings.detect_intent_semantic

    async def no_semantic(message, domain=None):
        return None

    preds = {name: [] for name in systems}
    for text in texts:
        if not keyword_only:
            hit = await real_semantic(text, domain)
            preds["semantic"].append({hit[0]} if hit else set())
            preds["hybrid"].append({i for i, _, _ in await embeddings.detect_intents_hybrid(text, domain)})
        embeddings.detect_intent_semantic = no_semantic
        preds["keyword"].append({i for i, _, _ in await embeddings.detect_intents_hybrid(text, domain)})
        embeddings.detect_intent_semantic = real_semantic

    main = systems[-1]  # hybrid normally, keyword in offline mode
    print(f"\n# Intent eval: {domain} / {dataset}  ({len(data)} messages, {sum(not g for g in gold)} with no intent)\n")
    print("| system   | micro P | micro R | micro F1 | false-trigger | exact match |")
    print("|----------|---------|---------|----------|---------------|-------------|")
    results = {name: score(gold, p, labels) for name, p in preds.items()}
    for name in systems:
        r = results[name]
        m = r["micro"]
        print(f"| {name:8} | {fmt(m['precision'])} | {fmt(m['recall'])} | {fmt(m['f1'])}  "
              f"| {fmt(r['false_trigger_rate'])}         | {fmt(r['exact_match'])}       |")

    print(f"\n## {main.capitalize()}, per intent\n")
    print("| intent       | P    | R    | F1   | tp | fp | fn |")
    print("|--------------|------|------|------|----|----|----|")
    for label, m in results[main]["per_label"].items():
        print(f"| {label:12} | {fmt(m['precision'])} | {fmt(m['recall'])} | {fmt(m['f1'])} "
              f"| {m['tp']:2} | {m['fp']:2} | {m['fn']:2} |")

    print(f"\n## {main.capitalize()} errors\n")
    for text, g, p in zip(texts, gold, preds[main]):
        if g != p:
            print(f"- expected {sorted(g) or '[]'} got {sorted(p) or '[]'}: {text}")

    if not keyword_only:
        await threshold_sweep(domain, texts, gold, labels)


async def threshold_sweep(domain, texts, gold, labels) -> None:
    """One-vs-rest per intent: positive if similarity to that intent's centroid >= t.
    Ignores the argmax between intents, so it's a guide, not an exact replay."""
    centroids = await embeddings.compute_intent_embeddings(domain)
    vectors = await embeddings.get_embeddings_batch(texts)
    print("\n## Semantic threshold sweep (one-vs-rest)\n")
    print("| intent       | current t | P / R / F1 at current | best-F1 t | P / R / F1 at best | max sim seen |")
    print("|--------------|-----------|-----------------------|-----------|--------------------|--------------|")
    for label in labels:
        sims = [embeddings.cosine_similarity(v, centroids[label]["embedding"]) for v in vectors]
        g = [{label} & s for s in gold]

        def at(t):
            return score(g, [{label} if s >= t else set() for s in sims], [label])["per_label"][label]

        current = centroids[label]["threshold"]
        best_t = max((round(0.30 + i * 0.01, 2) for i in range(61)), key=lambda t: at(t)["f1"] or 0)
        c, b = at(current), at(best_t)
        print(f"| {label:12} | {current:.2f}      | {fmt(c['precision'])} / {fmt(c['recall'])} / {fmt(c['f1'])}    "
              f"| {best_t:.2f}      | {fmt(b['precision'])} / {fmt(b['recall'])} / {fmt(b['f1'])} "
              f"| {max(sims):.2f}         |")


def fmt(x) -> str:
    return " —  " if x is None else f"{x:.2f}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--domain", default="ecommerce")
    parser.add_argument("--dataset", help="file name in evals/intents/ without .jsonl (default: domain)")
    parser.add_argument("--keyword-only", action="store_true", help="offline: skip embeddings")
    args = parser.parse_args()
    asyncio.run(run(args.domain, args.dataset, args.keyword_only))
