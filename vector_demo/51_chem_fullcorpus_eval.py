"""Full-corpus check: do the ChemRxiv formula queries separate Jina from Jina+BM25 with ~127k docs (exact search)?
Queries: 60 (stage 2) + 70 fresh + 60 common-formula ChemRxiv queries, run on chem-corpus (all six sets, exact kNN).
Rungs: bm25, jina, jina+bm25 (RRF 1:1).  Paired bootstrap CIs.  Writes data/chem/fullcorpus_results.json.
  python 51_chem_fullcorpus_eval.py [--boot 5000]
"""
import json, math, sys, concurrent.futures as cf
from collections import defaultdict
import numpy as np
from common import call
from chem_sets import DATA, IX

BOOT = int(sys.argv[sys.argv.index("--boot") + 1]) if "--boot" in sys.argv else 5000
W = 50
bm25 = lambda q: {"standard": {"query": {"match": {"content": q}}}}
jina = lambda q: {"standard": {"query": {"semantic": {"field": "text_jina", "query": q}}}}
CONF = {"bm25": bm25, "jina": jina,
        "jina+bm25": lambda q: {"rrf": {"retrievers": [bm25(q), jina(q)], "rank_window_size": 100}}}

queries, qrels = [], defaultdict(dict)
for d in ("multi", "holdout"):
    for l in open(DATA / d / "queries.jsonl"):
        q = json.loads(l)
        if q["kind"].startswith("chemrxiv"): queries.append({**q, "src": d})
    for r in map(json.loads, open(DATA / d / "qrels.jsonl")):
        if r["query"].startswith("chemrxiv:"): qrels[r["query"]][r["doc"]] = r["grade"]
print(len(queries), "queries")

# are the relevant docs actually in chem-corpus?
need = sorted({d for q in queries for d in qrels[q["_id"]]})
have = set()
for i in range(0, len(need), 500):
    have |= {h["_id"] for h in call("POST", f"/{IX}/_search", {"query": {"ids": {"values": need[i:i+500]}}, "size": 500, "_source": False})["hits"]["hits"]}
print(f"relevant docs present in {IX}: {len(have)}/{len(need)}")
missing = set(need) - have
queries = [q for q in queries if not (set(qrels[q["_id"]]) & missing)]
print(len(queries), "queries with all relevant docs present")

def score(ids, rel):
    dcg = sum(rel.get(d, 0) / math.log2(i + 2) for i, d in enumerate(ids[:10]))
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(sorted(rel.values(), reverse=True)[:10]))
    return (dcg / idcg if idcg else 0.0, next((1 / (i + 1) for i, d in enumerate(ids[:10]) if d in rel), 0.0),
            len(set(ids[:W]) & set(rel)) / len(rel))
def run(r): return [h["_id"] for h in call("POST", f"/{IX}/_search", {"retriever": r, "size": W, "_source": False}, timeout=600)["hits"]["hits"]]

jobs = [(n, q) for n in CONF for q in queries]
per = defaultdict(dict)
with cf.ThreadPoolExecutor(6) as ex:
    for (n, q), sc in zip(jobs, ex.map(lambda j: score(run(CONF[j[0]](j[1]["text"])), qrels[j[1]["_id"]]), jobs)):
        per[n][q["_id"]] = sc

rng = np.random.default_rng(7)
arr = lambda n, qs, i=0: np.array([per[n][q["_id"]][i] for q in qs])
def ci(x):
    b = rng.choice(x, size=(BOOT, len(x)), replace=True).mean(1)
    return float(x.mean()), float(np.percentile(b, 2.5)), float(np.percentile(b, 97.5))
groups = {"all chemrxiv": queries}
for k in dict.fromkeys(q["kind"] + ("/" + q["src"]) for q in queries):
    kind, src = k.split("/"); groups[k] = [q for q in queries if q["kind"] == kind and q["src"] == src]
PAIRS = [("jina+bm25", "jina"), ("bm25", "jina"), ("jina+bm25", "bm25")]
out = {"index": IX, "bootstrap": BOOT, "groups": {}}
for g, qs in groups.items():
    res = {"n": len(qs), "configs": {n: {m: dict(zip(("mean", "lo", "hi"), ci(arr(n, qs, i)))) for i, m in enumerate(("ndcg@10", "mrr@10", "recall@50"))} for n in CONF}, "paired": {}}
    print(f"\n=== {g} ({len(qs)}) ===")
    for n, c in res["configs"].items():
        d = c["ndcg@10"]; print(f"  {n:<11} nDCG@10 {d['mean']:.3f} [{d['lo']:.3f},{d['hi']:.3f}]  MRR {c['mrr@10']['mean']:.3f}  R@50 {c['recall@50']['mean']:.3f}")
    for a, b in PAIRS:
        m, lo, hi = ci(arr(a, qs) - arr(b, qs)); res["paired"][f"{a} - {b}"] = {"diff": m, "lo": lo, "hi": hi, "significant": bool(lo > 0 or hi < 0)}
        print(f"  {a} - {b}: {m:+.3f} [{lo:+.3f},{hi:+.3f}] {'*' if lo > 0 or hi < 0 else '(CI includes 0)'}")
    out["groups"][g] = res
(DATA / "fullcorpus_results.json").write_text(json.dumps(out, indent=1))
