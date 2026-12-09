"""Does the Jina reranker take BM25 + Jina above 0.9 on the FULL 127k chem-corpus (exact search)?
Query sets: the six stage 1 judged sets except Coconut (same 200-query shuffled sample as 42_chem_eval.py, source-filtered as there;
27 for ChemNQ) and the 190 ChemRxiv formula questions (60 + 70 + 60, no source filter, as in 51_chem_fullcorpus_eval.py).
Rungs: bm25, jina, jina+bm25 (RRF 1:1, window 100), each alone and with .jina-reranker-v3 over the top 50 (text field 'content').
Reports nDCG@10 / MRR@10 / Recall@50 with 95% bootstrap CIs, paired reranker effects, and a sequential latency sample.
  .venv/bin/python 54_chem_fullcorpus_rerank.py [--reranker .jina-reranker-v3] [--boot 5000]  -> data/chem/fullcorpus_rerank_results.json
"""
import json, math, random, sys, time, concurrent.futures as cf
from collections import defaultdict
import numpy as np
from common import call
from chem_sets import DATA, IX

arg = lambda n, d=None: sys.argv[sys.argv.index(n) + 1] if n in sys.argv else d
RERANKER, BOOT, K, W = arg("--reranker", ".jina-reranker-v3"), int(arg("--boot", 5000)), 100, 50
flt = lambda src: {"filter": {"term": {"source": src}}} if src else {}
def bm25(q, s): return {"standard": {"query": {"multi_match": {"query": q, "fields": ["title", "content"]}}, **flt(s)}}
def jina(q, s): return {"standard": {"query": {"semantic": {"field": "text_jina", "query": q}}, **flt(s)}}
def fuse(q, s): return {"rrf": {"retrievers": [bm25(q, s), jina(q, s)], "rank_window_size": K}}
def rer(inner, q): return {"text_similarity_reranker": {"retriever": inner, "field": "content", "inference_id": RERANKER, "inference_text": q, "rank_window_size": W}}
BASE = {"bm25": bm25, "jina": jina, "jina+bm25": fuse}
NAMES = list(BASE) + [n + "+rerank" for n in BASE]
def build(name, q, s): return rer(BASE[name[:-7]](q, s), q) if name.endswith("+rerank") else BASE[name](q, s)

rd = lambda p: [json.loads(l) for l in open(p)]
sets = {}
for key in ("chemrxiv", "chemnq", "chemhotpot", "scifact", "nfcorpus"):
    qt = {q["_id"]: q["text"] for q in rd(DATA / key / "queries.jsonl")}
    rel = defaultdict(dict)
    for r in rd(DATA / key / "qrels.jsonl"): rel[r["query"]][f"{key}:{r['doc']}"] = r["grade"]
    ids = sorted(q for q in rel if q in qt); random.Random(7).shuffle(ids)
    sets[key] = {"src": key, "q": [(i, qt[i], rel[i]) for i in ids[:200]]}
frel = defaultdict(dict); fq = []
for p in ("multi", "holdout"):
    fq += [q for q in rd(DATA / p / "queries.jsonl") if q["kind"].startswith("chemrxiv")]
    for r in rd(DATA / p / "qrels.jsonl"):
        if r["query"].startswith("chemrxiv:"): frel[r["query"]][r["doc"]] = r["grade"]
sets["chemrxiv formula questions"] = {"src": None, "q": [(q["_id"], q["text"], frel[q["_id"]]) for q in fq]}

def score(ids, rel):
    dcg = sum(rel.get(d, 0) / math.log2(i + 2) for i, d in enumerate(ids[:10]))
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(sorted(rel.values(), reverse=True)[:10]))
    return (dcg / idcg if idcg else 0.0, next((1 / (i + 1) for i, d in enumerate(ids[:10]) if d in rel), 0.0), len(set(ids[:W]) & set(rel)) / len(rel))
def run(r): return [h["_id"] for h in call("POST", f"/{IX}/_search", {"retriever": r, "size": W, "_source": False}, timeout=600)["hits"]["hits"]]

jobs = [(g, qid, t, rel, s["src"], n) for g, s in sets.items() for qid, t, rel in s["q"] for n in NAMES]
print(len(jobs), "searches", flush=True)
per = defaultdict(dict); t0 = time.time()
def work(j): g, qid, t, rel, src, n = j; return score(run(build(n, t, src)), rel)
with cf.ThreadPoolExecutor(6) as ex:
    for i, (j, sc) in enumerate(zip(jobs, ex.map(work, jobs))):
        per[(j[0], j[5])][j[1]] = sc
        if (i + 1) % 600 == 0: print(f"  {i + 1}/{len(jobs)}  {time.time() - t0:.0f}s", flush=True)

# sequential latency sample (client wall time incl. network, query embedding), 25 formula questions
lat = {}
sample = sets["chemrxiv formula questions"]["q"][:25]
for n in ("jina+bm25", "jina+bm25+rerank"):
    ts = []
    for qid, t, rel in sample:
        a = time.time(); run(build(n, t, None)); ts.append(time.time() - a)
    lat[n] = {"median_s": float(np.median(ts)), "p90_s": float(np.percentile(ts, 90)), "n": len(ts)}
print("latency (sequential, 25 queries):", {k: {m: round(v, 2) if m != "n" else v for m, v in d.items()} for k, d in lat.items()})

rng = np.random.default_rng(7)
def ci(x):
    b = rng.choice(x, size=(BOOT, len(x)), replace=True).mean(1)
    return float(x.mean()), float(np.percentile(b, 2.5)), float(np.percentile(b, 97.5))
out = {"index": IX, "reranker": RERANKER, "window": W, "bootstrap": BOOT, "latency": lat, "sets": {}}
for g, s in sets.items():
    ids = [q[0] for q in s["q"]]
    a = lambda n, i=0: np.array([per[(g, n)][q][i] for q in ids])
    res = {"n": len(ids), "configs": {n: {m: dict(zip(("mean", "lo", "hi"), ci(a(n, i)))) for i, m in enumerate(("ndcg@10", "mrr@10", "recall@50"))} for n in NAMES}, "paired": {}}
    for x, y in (("jina+bm25+rerank", "jina+bm25"), ("jina+bm25+rerank", "jina+rerank"), ("jina+bm25+rerank", "bm25+rerank"), ("jina+bm25", "jina")):
        m, lo, hi = ci(a(x) - a(y)); res["paired"][f"{x} - {y}"] = {"diff": m, "lo": lo, "hi": hi, "significant": bool(lo > 0 or hi < 0)}
    out["sets"][g] = res
    print(f"\n=== {g} ({res['n']} queries) ===")
    for n, c in res["configs"].items(): d = c["ndcg@10"]; print(f"  {n:<18} nDCG@10 {d['mean']:.3f} [{d['lo']:.3f},{d['hi']:.3f}]  MRR {c['mrr@10']['mean']:.3f}  R@50 {c['recall@50']['mean']:.3f}")
    for k, v in res["paired"].items(): print(f"  {k}: {v['diff']:+.3f} [{v['lo']:+.3f},{v['hi']:+.3f}] {'*' if v['significant'] else '(CI includes 0)'}")
(DATA / "fullcorpus_rerank_results.json").write_text(json.dumps(out, indent=1))
