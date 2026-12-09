"""SciBERT step 3: score known-item retrieval over the abstracts, self-hosted model vs EIS models.

One query per paper; the target is that paper. Reports MRR@10, recall@1, recall@10 and median
query latency per method. Writes data/scibert_results.json.

Read the honest-numbers note in RUNBOOK.md before presenting any of this: the corpus is synthetic
and small, and SciBERT is a pretrained masked-LM with mean pooling, not a tuned sentence encoder.
"""
import json, os, pathlib, statistics, time
from common import call

IX = "papers-scibert"
SCIBERT_ID = os.environ.get("SCIBERT_ENDPOINT_ID", "scibert-gcp")
HERE = pathlib.Path(__file__).parent
D = json.loads((HERE / "data" / "papers.json").read_text())
OUT = HERE / "data" / "scibert_results.json"
K = 10

METHODS = {
    "bm25":    lambda q: {"query": {"multi_match": {"query": q, "fields": ["title^2", "abstract", "keywords"]}}},
    "scibert": lambda q: {"query": {"semantic": {"field": "abstract_scibert", "query": q}}},
    "jina":    lambda q: {"query": {"semantic": {"field": "abstract_jina", "query": q}}},
    "elser":   lambda q: {"query": {"semantic": {"field": "abstract_elser", "query": q}}},
    "hybrid_scibert_bm25": lambda q: {"retriever": {"rrf": {"rank_window_size": 20, "retrievers": [
        {"standard": {"query": {"multi_match": {"query": q, "fields": ["title^2", "abstract"]}}}},
        {"standard": {"query": {"semantic": {"field": "abstract_scibert", "query": q}}}}]}}},
}


def rank_of(target, hits):
    for i, h in enumerate(hits, 1):
        if h["_id"] == target:
            return i
    return None


def run(method, body_fn):
    ranks, lats = [], []
    for p in D["papers"]:
        body = {"size": K, "_source": ["paper_id", "title"], **body_fn(p["query"])}
        t0 = time.time()
        r = call("POST", f"/{IX}/_search", body, timeout=300)
        lats.append((time.time() - t0) * 1000)
        ranks.append(rank_of(p["paper_id"], r["hits"]["hits"]))
    found = [r for r in ranks if r]
    return {
        "mrr@10": round(sum(1 / r for r in found) / len(ranks), 4),
        "recall@1": round(sum(1 for r in found if r == 1) / len(ranks), 4),
        "recall@10": round(len(found) / len(ranks), 4),
        "median_latency_ms": round(statistics.median(lats), 1),
        "p95_latency_ms": round(sorted(lats)[int(len(lats) * 0.95) - 1], 1),
        "queries": len(ranks),
    }


if __name__ == "__main__":
    n = call("GET", f"/{IX}/_count")["count"]
    print(f"{IX}: {n} papers, {len(D['papers'])} known-item queries\n")
    results = {}
    for name, fn in METHODS.items():
        print(f"running {name} ...", flush=True)
        results[name] = run(name, fn)
        print(f"  {json.dumps(results[name])}")

    # per-field breakdown for the self-hosted model vs the general one
    by_field = {}
    for method in ("scibert", "jina"):
        for p in D["papers"]:
            r = call("POST", f"/{IX}/_search",
                     {"size": K, "_source": ["paper_id"], **METHODS[method](p["query"])})
            rank = rank_of(p["paper_id"], r["hits"]["hits"])
            by_field.setdefault(p["field"], {}).setdefault(method, []).append(1 / rank if rank else 0.0)
    by_field = {f: {m: round(sum(v) / len(v), 4) for m, v in d.items()} for f, d in by_field.items()}

    ep = call("GET", f"/_inference/text_embedding/{SCIBERT_ID}")
    OUT.write_text(json.dumps({
        "index": IX, "corpus_size": n, "synthetic_corpus": True, "k": K,
        "scibert_endpoint": {"service": ep["endpoints"][0]["service"],
                             "url": ep["endpoints"][0]["service_settings"].get("url")},
        "overall": results, "mrr_by_field": by_field,
    }, indent=1))
    print(f"\nwrote {OUT.name}")
    print(json.dumps(by_field, indent=1))
