"""Chemistry hybrid walkthrough: capture live outcomes into data/chem_hybrid_results.json (read by build_chem_hybrid_walkthrough.py).

Run order: 43_chem_multi_prepare.py, 44_chem_multi_index.py, 45_chem_multi_eval.py, 46_chem_hybrid_flow.py, (optional) 48_chem_weight_eval.py, 49_chem_holdout_prepare.py + 50_chem_holdout_eval.py, then (optional) 51_chem_fullcorpus_eval.py, 52_chem_formula_rescore.py, 53_chem_formula_routing.py, 54_chem_fullcorpus_rerank.py, then this.
It stores (a) the metric ladder and the BM25 effect/dial analysis from steps 35-36, (b) live top-hit lists for
example queries at every rung of the ladder, (c) index and endpoint facts. Endpoint URLs and API keys are NOT stored.
Needs ES_URL / ELASTIC_API_KEY. Stdlib + the same helpers as the rest of the demo.
"""
import datetime, json, pathlib
from collections import defaultdict
from common import call
from chem_sets import DATA

IX = "chem-multi"
M = DATA / "multi"
need = [M / "results.json", M / "hybrid_analysis.json"]
for p in need:
    if not p.exists():
        raise SystemExit(f"missing {p.name}: run 45_chem_multi_eval.py and 46_chem_hybrid_flow.py first")
metrics = json.loads((M / "results.json").read_text())["results"]
analysis = json.loads((M / "hybrid_analysis.json").read_text())
RERANKER = analysis["reranker"]
queries = {q["_id"]: q for q in map(json.loads, open(M / "queries.jsonl"))}
qrels = defaultdict(dict)
for r in map(json.loads, open(M / "qrels.jsonl")):
    qrels[r["query"]][r["doc"]] = r["grade"]
SEM = ["text_jina", "text_scibert", "text_chemberta"]
W = 50

bm25 = lambda q: {"standard": {"query": {"match": {"content": q}}}}
sem = lambda f, q: {"standard": {"query": {"semantic": {"field": f, "query": q}}}}
rrf = lambda rs: {"rrf": {"retrievers": rs, "rank_window_size": 100}}
def rerank(inner, q):
    return {"text_similarity_reranker": {"retriever": inner, "field": "content", "inference_id": RERANKER,
                                         "inference_text": q, "rank_window_size": W}}
sem3 = lambda q: [sem(f, q) for f in SEM]
RUNGS = [  # key, label, builder
    ("bm25", "BM25 (lexical)", bm25),
    ("jina", "Jina v5 (semantic)", lambda q: sem("text_jina", q)),
    ("scibert", "SciBERT (semantic)", lambda q: sem("text_scibert", q)),
    ("chemberta", "ChemBERTa (semantic)", lambda q: sem("text_chemberta", q)),
    ("rrf3", "RRF of the 3 semantic models", lambda q: rrf(sem3(q))),
    ("rrf4", "Hybrid: BM25 + the 3 semantic models", lambda q: rrf([bm25(q)] + sem3(q))),
    ("rrf4_w2", "Hybrid, BM25 weight x2", lambda q: rrf([{"retriever": bm25(q), "weight": 2.0}] + [{"retriever": s, "weight": 1.0} for s in sem3(q)])),
    ("rrf4+rerank", "Hybrid + reranker", lambda q: rerank(rrf([bm25(q)] + sem3(q)), q)),
]

def snippet(d):
    t = (d.get("title") + ": " if d.get("title") else "") + d["content"]
    return t if len(t) <= 170 else t[:167] + "..."

def run(q, builder, rel):
    hits = call("POST", f"/{IX}/_search", {"retriever": builder(q["text"]), "size": W, "_source": ["content", "title", "source"]},
                timeout=600)["hits"]["hits"]
    rank = next((i + 1 for i, h in enumerate(hits) if h["_id"] in rel), None)
    top = [{"rank": i + 1, "id": h["_id"], "relevant": h["_id"] in rel, "text": snippet(h["_source"])} for i, h in enumerate(hits[:5])]
    return {"rank_of_relevant": rank, "top": top}

# ---- example queries: for each kind the biggest BM25 gain and the biggest BM25 loss (from 36), if any ----
examples = []
for kind, eff in analysis["effects"].items():
    for tag, key in (("BM25 helps the 3-model fusion", "gains"), ("BM25 hurts the 3-model fusion", "losses")):
        if not eff[key]: continue
        e = eff[key][0]; q = queries[e["query_id"]]; rel = qrels[q["_id"]]
        print(f"capturing {kind} / {tag}: {q['text'][:70]}", flush=True)
        examples.append({"kind": kind, "tag": tag, "query": q["text"], "relevant_ids": list(rel),
                         "rungs": [{"key": k, "label": lbl, **run(q, b, rel)} for k, lbl, b in RUNGS]})

# ---- facts about the index and endpoints (no URLs, no keys) ----
models = {}
for kind, iid in (("text_embedding", ".jina-embeddings-v5-text-small"), ("text_embedding", "scibert-gcp"),
                  ("text_embedding", "chemberta-gcp"), ("rerank", RERANKER)):
    try:
        e = call("GET", f"/_inference/{kind}/{iid}")["endpoints"][0]; ss = e.get("service_settings", {})
        models[iid] = {"task_type": e["task_type"], "service": e["service"],
                       "model_id": ss.get("model_id", ""), "dimensions": ss.get("dimensions"),
                       "hosting": "your GCP VM (CPU)" if iid.endswith("-gcp") else "Elastic Inference Service"}
    except SystemExit as err:
        models[iid] = {"error": str(err)[:160]}
by_source = {b["key"]: b["doc_count"] for b in call("POST", f"/{IX}/_search", {"size": 0, "aggs": {"s": {"terms": {"field": "source"}}}})["aggregations"]["s"]["buckets"]}
mapping = call("GET", f"/{IX}/_mapping")[IX]["mappings"]["properties"]
sample = {k: next(q["text"] for q in queries.values() if q["kind"] == k) for k in {q["kind"] for q in queries.values()}}

wf = M / "weights_results.json"           # optional: from 48_chem_weight_eval.py
hf = DATA / "holdout" / "results.json"    # optional: from 50_chem_holdout_eval.py (per-query scores are left out of the page)
holdout = json.loads(hf.read_text()) if hf.exists() else None
if holdout: holdout.pop("per_query", None)
ff = DATA / "fullcorpus_results.json"   # optional: from 51_chem_fullcorpus_eval.py (all 127k docs, exact search)
fullcorpus = json.loads(ff.read_text()) if ff.exists() else None
f52, f53 = DATA / "formula_rescore_results.json", DATA / "formula_routing_results.json"   # optional: formula->SMILES exact leg + routing
fr_ = DATA / "fullcorpus_rerank_results.json"   # optional: from 54_chem_fullcorpus_rerank.py (reranker on all 127k docs)
fullcorpus_rerank = json.loads(fr_.read_text()) if fr_.exists() else None
formula = {"rescore": json.loads(f52.read_text()), "routing": json.loads(f53.read_text())} if f52.exists() and f53.exists() else None
out = {"captured": datetime.date.today().isoformat(), "reranker": RERANKER,
       "weights": json.loads(wf.read_text()) if wf.exists() else None, "holdout": holdout, "fullcorpus": fullcorpus, "formula": formula, "fullcorpus_rerank": fullcorpus_rerank,
       "corpus": {"docs": call("GET", f"/{IX}/_count")["count"], "by_source": by_source},
       "n_queries": {k: v["n"] for k, v in metrics.items() if k != "all"},
       "sample_queries": sample, "models": models, "metrics": metrics, "analysis": analysis, "examples": examples,
       "mapping": {k: ({"type": v["type"], **({"inference_id": v["inference_id"]} if "inference_id" in v else {})}) for k, v in mapping.items()}}
(DATA.parent / "chem_hybrid_results.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
print("wrote data/chem_hybrid_results.json:", len(examples), "example queries,", len(models), "endpoints")
