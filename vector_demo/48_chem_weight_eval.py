"""Down-weight SciBERT and ChemBERTa inside the RRF, re-run the eval, with a tune/hold-out split.

Grid: weight s on SciBERT AND ChemBERTa (Jina fixed at 1) x weight b on BM25. s=0 drops them (= the classic Jina + BM25 hybrid when b>0).
Honest tuning: the 120 queries are split 50/50 per kind with a fixed seed. The best (s, b) per query kind is chosen on the TUNE half
and then scored on the HOLD-OUT half, which it never saw. Baselines are scored on the same hold-out half.

Needs 45_chem_multi_eval.py's index (chem-multi) and data from 43_chem_multi_prepare.py.  ~5 min.
  python 48_chem_weight_eval.py [--reranker .jina-reranker-v3] [--seed 11]
Writes data/chem/multi/weights_results.json.
"""
import json, math, random, sys, concurrent.futures as cf
from collections import defaultdict
from common import call
from chem_sets import DATA

IX = "chem-multi"
arg = lambda n, d=None: sys.argv[sys.argv.index(n) + 1] if n in sys.argv else d
RERANKER, SEED, W = arg("--reranker", ".jina-reranker-v3"), int(arg("--seed", 11)), 50
S_GRID, B_GRID = [0, 0.1, 0.25, 0.5, 1], [0, 1, 2, 4]
SEM = [("text_jina", None), ("text_scibert", "s"), ("text_chemberta", "s")]      # None = fixed weight 1

bm25 = lambda q: {"standard": {"query": {"match": {"content": q}}}}
sem = lambda f, q: {"standard": {"query": {"semantic": {"field": f, "query": q}}}}

def rrf_cfg(q, s, b):
    rs = []
    if b > 0: rs.append({"retriever": bm25(q), "weight": float(b)})
    for f, role in SEM:
        w = 1.0 if role is None else float(s)
        if w > 0: rs.append({"retriever": sem(f, q), "weight": w})
    return {"rrf": {"retrievers": rs, "rank_window_size": 100}}

def rerank(inner, q):
    return {"text_similarity_reranker": {"retriever": inner, "field": "content", "inference_id": RERANKER,
                                         "inference_text": q, "rank_window_size": W}}

def run(retriever):
    return [h["_id"] for h in call("POST", f"/{IX}/_search", {"retriever": retriever, "size": W, "_source": False},
                                   timeout=600)["hits"]["hits"]]

def score(ids, rel):
    dcg = sum(rel.get(d, 0) / math.log2(i + 2) for i, d in enumerate(ids[:10]))
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(sorted(rel.values(), reverse=True)[:10]))
    return (dcg / idcg if idcg else 0.0, next((1 / (i + 1) for i, d in enumerate(ids[:10]) if d in rel), 0.0),
            len(set(ids[:W]) & set(rel)) / len(rel))

queries = [json.loads(l) for l in open(DATA / "multi/queries.jsonl")]
qrels = defaultdict(dict)
for r in map(json.loads, open(DATA / "multi/qrels.jsonl")):
    qrels[r["query"]][r["doc"]] = r["grade"]
kinds = sorted({q["kind"] for q in queries})

# fixed 50/50 split per kind
split = {}
for k in kinds:
    ids = sorted(q["_id"] for q in queries if q["kind"] == k)
    random.Random(SEED).shuffle(ids)
    for i, qid in enumerate(ids): split[qid] = "tune" if i % 2 == 0 else "holdout"

configs = {f"s={s:g},b={b:g}": (lambda q, s=s, b=b: rrf_cfg(q, s, b)) for s in S_GRID for b in B_GRID if not (s == 0 and b == 0)}
configs["bm25 alone"] = bm25
jobs = [(name, q) for name in configs for q in queries]

def work(job):
    name, q = job
    return score(run(configs[name](q["text"])), qrels[q["_id"]])

per = defaultdict(dict)            # config -> qid -> (ndcg, mrr, recall)
with cf.ThreadPoolExecutor(6) as ex:
    for i, ((name, q), sc) in enumerate(zip(jobs, ex.map(work, jobs))):
        per[name][q["_id"]] = sc
        if (i + 1) % 480 == 0: print(f"  {i + 1}/{len(jobs)} searches", flush=True)

def mean(name, kind, part, idx=0):
    xs = [per[name][q["_id"]][idx] for q in queries if q["kind"] == kind and (part == "all" or split[q["_id"]] == part)]
    return sum(xs) / len(xs)

out = {"seed": SEED, "s_grid": S_GRID, "b_grid": B_GRID, "reranker": RERANKER, "kinds": {}}
for kind in kinds:
    n = {p: sum(1 for q in queries if q["kind"] == kind and (p == "all" or split[q["_id"]] == p)) for p in ("tune", "holdout")}
    grid = {name: {"tune": mean(name, kind, "tune"), "holdout": mean(name, kind, "holdout"),
                   "all": mean(name, kind, "all")} for name in per}
    cand = [c for c in per if c != "bm25 alone"]
    best = max(cand, key=lambda c: grid[c]["tune"])
    # rerank on the hold-out half only, for the chosen config and the baselines (saves reranker calls)
    held = [q for q in queries if q["kind"] == kind and split[q["_id"]] == "holdout"]
    def rr(name):
        s_, b_ = (float(x.split("=")[1]) for x in name.split(","))
        with cf.ThreadPoolExecutor(6) as ex:
            sc = list(ex.map(lambda q: score(run(rerank(rrf_cfg(q["text"], s_, b_), q["text"])), qrels[q["_id"]]), held))
        return sum(x[0] for x in sc) / len(sc)
    reranked = {c: rr(c) for c in dict.fromkeys([best, "s=1,b=1", "s=0,b=1"])}
    out["kinds"][kind] = {"n": n, "grid": grid, "best_on_tune": best, "reranked_holdout_ndcg": reranked,
                          "holdout": {"chosen": grid[best]["holdout"], "equal_weights_hybrid": grid["s=1,b=1"]["holdout"],
                                      "jina_plus_bm25": grid["s=0,b=1"]["holdout"], "bm25_alone": grid["bm25 alone"]["holdout"],
                                      "semantic_only_equal": grid["s=1,b=0"]["holdout"]}}
    print(f"\n=== {kind}  (tune {n['tune']} queries, hold-out {n['holdout']}) ===")
    print("nDCG@10 on the TUNE half; rows = SciBERT/ChemBERTa weight s, columns = BM25 weight b (Jina = 1)")
    print(f"{'s':>6} " + "".join(f"{'b=' + str(b):>9}" for b in B_GRID))
    for s in S_GRID:
        print(f"{s:>6g} " + "".join(f"{grid[f's={s:g},b={b:g}']['tune']:>9.3f}" if not (s == 0 and b == 0) else f"{'-':>9}" for b in B_GRID))
    h = out["kinds"][kind]["holdout"]
    print(f"best on tune half: {best}  (tune nDCG {grid[best]['tune']:.3f})")
    print(f"HOLD-OUT nDCG@10:  chosen {h['chosen']:.3f} | equal weights (all 1, BM25 1) {h['equal_weights_hybrid']:.3f} | "
          f"Jina+BM25 {h['jina_plus_bm25']:.3f} | semantic-only equal {h['semantic_only_equal']:.3f} | BM25 alone {h['bm25_alone']:.3f}")
    print("HOLD-OUT nDCG@10 after reranker (top 50): " + " | ".join(f"{c} {v:.3f}" for c, v in reranked.items()))

(DATA / "multi/weights_results.json").write_text(json.dumps(out, indent=1))
print("\nwrote data/chem/multi/weights_results.json")
