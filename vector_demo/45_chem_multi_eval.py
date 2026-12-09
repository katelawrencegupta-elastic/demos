"""Multi-model experiment, step 3: Jina + SciBERT + ChemBERTa -> RRF -> Jina reranker, on formula-heavy queries.

Pipeline under test (all server-side, one _search call):
    jina ─┐
 scibert ─┼─ rrf (window 100) ─ text_similarity_reranker (.jina-reranker-v3, top 50 re-scored on `content`)
chemberta ┘

Rows reported, per query kind (coconut-formula = formula -> SMILES, chemrxiv-formula = formula inside a question):
  bm25 / jina / scibert / chemberta      single retrievers, the baselines the fusion has to beat
  jina+bm25                              classic hybrid: one embedding model + BM25
  rrf3                                   RRF of the three embedding models
  rrf3+rerank                            the pipeline you asked for
  rrf4 / rrf4+rerank                     ablation: BM25 added to the fusion
Metrics: nDCG@10, MRR@10, Recall@50 (50 = the reranker's window, so every row is judged on the same pool).
Writes data/chem/multi/results.json (+ per-query ranks, for error analysis).

  python 45_chem_multi_eval.py [--reranker .jina-reranker-v3] [--window 50]
"""
import json, math, sys, concurrent.futures as cf
from collections import defaultdict
from common import call
from chem_sets import DATA

IX = "chem-multi"
arg = lambda n, d=None: sys.argv[sys.argv.index(n) + 1] if n in sys.argv else d
RERANKER, W = arg("--reranker", ".jina-reranker-v3"), int(arg("--window", 50))
FIELDS = {"jina": "text_jina", "scibert": "text_scibert", "chemberta": "text_chemberta"}

bm25 = lambda q: {"standard": {"query": {"match": {"content": q}}}}
sem = lambda f: (lambda q: {"standard": {"query": {"semantic": {"field": f, "query": q}}}})
rrf = lambda *rs: {"rrf": {"retrievers": list(rs), "rank_window_size": 100}}
rerank = lambda inner, q: {"text_similarity_reranker": {"retriever": inner, "field": "content", "inference_id": RERANKER,
                                                        "inference_text": q, "rank_window_size": W}}
R = {
    "bm25": bm25,
    "jina": sem("text_jina"), "scibert": sem("text_scibert"), "chemberta": sem("text_chemberta"),
    "jina+bm25": lambda q: rrf(bm25(q), sem("text_jina")(q)),      # the classic two-way hybrid: one embedding model + lexical
    "rrf3": lambda q: rrf(*[sem(f)(q) for f in FIELDS.values()]),
    "rrf3+rerank": lambda q: rerank(rrf(*[sem(f)(q) for f in FIELDS.values()]), q),
    "rrf4": lambda q: rrf(bm25(q), *[sem(f)(q) for f in FIELDS.values()]),
    "rrf4+rerank": lambda q: rerank(rrf(bm25(q), *[sem(f)(q) for f in FIELDS.values()]), q),
}


def run(name, q):
    body = {"retriever": R[name](q), "size": W, "_source": False}
    return [h["_id"] for h in call("POST", f"/{IX}/_search", body, timeout=600)["hits"]["hits"]]


def score(ranked, rel):
    dcg = sum(rel.get(d, 0) / math.log2(i + 2) for i, d in enumerate(ranked[:10]))
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(sorted(rel.values(), reverse=True)[:10]))
    return (dcg / idcg if idcg else 0.0,
            next((1 / (i + 1) for i, d in enumerate(ranked[:10]) if d in rel), 0.0),
            len(set(ranked[:W]) & set(rel)) / len(rel))


queries = [json.loads(l) for l in open(DATA / "multi/queries.jsonl")]
qrels = defaultdict(dict)
for r in map(json.loads, open(DATA / "multi/qrels.jsonl")):
    qrels[r["query"]][r["doc"]] = r["grade"]

per_query = defaultdict(dict)          # name -> qid -> ranked ids
for name in R:
    with cf.ThreadPoolExecutor(6) as ex:
        for q, ranked in zip(queries, ex.map(lambda q: run(name, q["text"]), queries)):
            per_query[name][q["_id"]] = ranked
    print(f"{name} done", flush=True)

results = {}
for kind in sorted({q["kind"] for q in queries}) + ["all"]:
    qs = [q for q in queries if kind in ("all", q["kind"])]
    results[kind] = {"n": len(qs)}
    for name in R:
        m = [score(per_query[name][q["_id"]], qrels[q["_id"]]) for q in qs]
        results[kind][name] = dict(zip(("ndcg@10", "mrr@10", f"recall@{W}"), (sum(x[i] for x in m) / len(m) for i in range(3))))

(DATA / "multi/results.json").write_text(json.dumps({"results": results, "ranked": per_query}, indent=1))
for kind, res in results.items():
    print(f"\n{kind}  ({res['n']} queries)\n  {'retriever':<14}{'nDCG@10':>9}{'MRR@10':>8}{f'R@{W}':>8}")
    for name in R:
        m = res[name]; print(f"  {name:<14}{m['ndcg@10']:>9.3f}{m['mrr@10']:>8.3f}{m[f'recall@{W}']:>8.3f}")
