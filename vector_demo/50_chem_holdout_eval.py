"""Larger hold-out, step 2: score PRE-REGISTERED configurations on fresh queries, with bootstrap confidence intervals.

Nothing here is tuned on these queries. The configurations are fixed in advance from the 30/30 tuning in 48_chem_weight_eval.py,
run on the exact-search index (see RUNBOOK: the first, approximate-kNN index silently lost ~25% of Jina hits and is not used):
    bm25            BM25 alone
    jina            Jina v5 alone
    s1_b1           equal weights, BM25 weight 1        (the step 5 hybrid: all four retrievers at 1)
    s0_b1           SciBERT/ChemBERTa dropped, BM25 1   (classic Jina + BM25)  <- the configuration the tune half chose
    s0_b4           EXPLORATORY: dropped, BM25 weight 4 (chosen on the earlier, flawed index)
    s0_b16          EXPLORATORY: dropped, BM25 weight 16
Reranked (ChemRxiv kinds only): bm25+rerank, s1_b1+rerank, s0_b1+rerank, s0_b4+rerank (.jina-reranker-v3, top 50).
Reported: mean nDCG@10 / MRR@10 / Recall@50 with 95% bootstrap CIs over queries, and PAIRED differences (same queries) with CIs.
Post-hoc split of the ChemRxiv-fresh kind into 'mixed-case/parenthesised formula' vs 'all-caps token only' (the latter can be a
gene/protein ID such as FKBP51 that happens to be spelled with element symbols).
Needs 49_chem_holdout_prepare.py and the documents indexed.  ~6 min.   Writes data/chem/holdout/results.json.
  python 50_chem_holdout_eval.py [--reranker .jina-reranker-v3] [--boot 5000]
"""
import json, math, re, sys, concurrent.futures as cf
from collections import defaultdict
import numpy as np
from common import call
from chem_sets import DATA

IX = "chem-multi"
arg = lambda n, d=None: sys.argv[sys.argv.index(n) + 1] if n in sys.argv else d
RERANKER, BOOT, W = arg("--reranker", ".jina-reranker-v3"), int(arg("--boot", 5000)), 50
H = DATA / "holdout"

bm25 = lambda q: {"standard": {"query": {"match": {"content": q}}}}
sem = lambda f, q: {"standard": {"query": {"semantic": {"field": f, "query": q}}}}
def hybrid(q, s, b):
    rs = []
    if b > 0: rs.append({"retriever": bm25(q), "weight": float(b)})
    for f, w in (("text_jina", 1.0), ("text_scibert", s), ("text_chemberta", s)):
        if w > 0: rs.append({"retriever": sem(f, q), "weight": float(w)})
    return {"rrf": {"retrievers": rs, "rank_window_size": 100}}
rerank = lambda inner, q: {"text_similarity_reranker": {"retriever": inner, "field": "content", "inference_id": RERANKER,
                                                        "inference_text": q, "rank_window_size": W}}
CONF = {"bm25": lambda q: bm25(q), "jina": lambda q: sem("text_jina", q),
        "s1_b1": lambda q: hybrid(q, 1, 1), "s0_b1": lambda q: hybrid(q, 0, 1),
        "s0_b4": lambda q: hybrid(q, 0, 4), "s0_b16": lambda q: hybrid(q, 0, 16)}
RER = {"bm25+rerank": lambda q: rerank(bm25(q), q), "s1_b1+rerank": lambda q: rerank(hybrid(q, 1, 1), q),
       "s0_b1+rerank": lambda q: rerank(hybrid(q, 0, 1), q), "s0_b4+rerank": lambda q: rerank(hybrid(q, 0, 4), q)}

def score(ids, rel):
    dcg = sum(rel.get(d, 0) / math.log2(i + 2) for i, d in enumerate(ids[:10]))
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(sorted(rel.values(), reverse=True)[:10]))
    return (dcg / idcg if idcg else 0.0, next((1 / (i + 1) for i, d in enumerate(ids[:10]) if d in rel), 0.0),
            len(set(ids[:W]) & set(rel)) / len(rel))

def run(retriever):
    return [h["_id"] for h in call("POST", f"/{IX}/_search", {"retriever": retriever, "size": W, "_source": False}, timeout=600)["hits"]["hits"]]

queries = [json.loads(l) for l in open(H / "queries.jsonl")]
qrels = defaultdict(dict)
for r in map(json.loads, open(H / "qrels.jsonl")): qrels[r["query"]][r["doc"]] = r["grade"]

# post-hoc label: is the formula obviously a formula (lowercase letter or parenthesis), or an all-caps token that could be a gene ID?
TOK = re.compile(r"(?<![A-Za-z0-9])((?:[A-Z][a-z]?\d*|\((?:[A-Z][a-z]?\d*)+\)\d*){2,})(?![a-z0-9])")
def style(t):
    toks = [m.group(1) for m in TOK.finditer(t) if re.search(r"\d", m.group(1)) and len(m.group(1)) >= 4]
    return "mixed-case/parenthesised" if any(re.search(r"[a-z(]", x) for x in toks) else "all-caps only"
for q in queries: q["style"] = style(q["text"]) if q["kind"] == "chemrxiv-formula-fresh" else None

jobs = [(n, q) for n in CONF for q in queries] + [(n, q) for n in RER for q in queries if q["kind"].startswith("chemrxiv")]
allc = {**CONF, **RER}
per = defaultdict(dict)
def work(j):
    n, q = j
    return score(run(allc[n](q["text"])), qrels[q["_id"]])
with cf.ThreadPoolExecutor(6) as ex:
    for i, ((n, q), sc) in enumerate(zip(jobs, ex.map(work, jobs))):
        per[n][q["_id"]] = sc
        if (i + 1) % 500 == 0: print(f"  {i + 1}/{len(jobs)} searches", flush=True)

rng = np.random.default_rng(7)
def arr(n, qs, idx=0): return np.array([per[n][q["_id"]][idx] for q in qs])
def ci(x):
    b = rng.choice(x, size=(BOOT, len(x)), replace=True).mean(1)
    return float(x.mean()), float(np.percentile(b, 2.5)), float(np.percentile(b, 97.5))
def paired(a, b, qs):
    d = arr(a, qs) - arr(b, qs)
    m, lo, hi = ci(d)
    return {"diff": m, "lo": lo, "hi": hi, "significant": bool(lo > 0 or hi < 0)}

groups = {k: [q for q in queries if q["kind"] == k] for k in dict.fromkeys(q["kind"] for q in queries)}
for st in ("mixed-case/parenthesised", "all-caps only"):
    groups[f"chemrxiv-formula-fresh [{st}]"] = [q for q in groups["chemrxiv-formula-fresh"] if q["style"] == st]
PAIRS = [("s0_b1", "jina"), ("s0_b4", "jina"), ("s1_b1", "jina"), ("s0_b4", "s1_b1"), ("s0_b1", "s1_b1"), ("s0_b4", "bm25"), ("s0_b1", "bm25"), ("s0_b4", "s0_b1"), ("bm25", "jina"),
         ("s0_b4+rerank", "bm25+rerank"), ("s0_b4+rerank", "s0_b4"), ("bm25+rerank", "bm25"), ("s1_b1+rerank", "s1_b1")]
out = {"reranker": RERANKER, "bootstrap": BOOT, "groups": {},
       "per_query": {n: {qid: list(v) for qid, v in d.items()} for n, d in per.items()}}
for g, qs in groups.items():
    if not qs: continue
    res = {"n": len(qs), "configs": {}, "paired": {}}
    for n in per:
        if all(q["_id"] in per[n] for q in qs):
            res["configs"][n] = {m: dict(zip(("mean", "lo", "hi"), ci(arr(n, qs, i)))) for i, m in enumerate(("ndcg@10", "mrr@10", "recall@50"))}
    for a, b in PAIRS:
        if a in res["configs"] and b in res["configs"]: res["paired"][f"{a} - {b}"] = paired(a, b, qs)
    out["groups"][g] = res
    print(f"\n=== {g}  ({len(qs)} queries) ===")
    print(f"{'config':<14}{'nDCG@10 [95% CI]':<26}{'MRR@10':>8}{'R@50':>8}")
    for n, c in res["configs"].items():
        d = c["ndcg@10"]; print(f"{n:<14}{d['mean']:.3f} [{d['lo']:.3f}, {d['hi']:.3f}]".ljust(40) + f"{c['mrr@10']['mean']:>8.3f}{c['recall@50']['mean']:>8.3f}")
    print("paired nDCG@10 differences (same queries):")
    for k, v in res["paired"].items():
        print(f"  {k:<26}{v['diff']:+.3f} [{v['lo']:+.3f}, {v['hi']:+.3f}] {'*' if v['significant'] else '(CI includes 0)'}")
(H / "results.json").write_text(json.dumps(out, indent=1))
print("\nwrote data/chem/holdout/results.json   (* = 95% CI excludes zero)")
