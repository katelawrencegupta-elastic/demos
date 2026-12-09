"""Chemistry/materials corpus, stage 1 step 3: measure retrieval relevancy against the human-judged qrels.

Retrievers compared, per source set:
  bm25          match on content                                   (lexical baseline)
  bm25_formula  + content.formula (case-sensitive, sub/superscript folding)
  jina          semantic query on text_jina                         (.jina-embeddings-v5-text-small via EIS)
  hybrid        RRF of bm25_formula + jina
  enriched      hybrid + exact match on RDKit-computed formula_calc (only changes the coconut set; labeled
                separately because it uses structure knowledge the plain text retrievers do not have)

Metrics: nDCG@10, Recall@100, MRR@10 (macro-averaged over queries). Writes data/chem/eval_results.json.
  python 42_chem_eval.py                       # 200 sampled queries per set
  python 42_chem_eval.py --queries 1000        # more queries, tighter confidence
  python 42_chem_eval.py --only coconut,scifact
"""
import json, math, random, sys, concurrent.futures as cf
from collections import defaultdict
from common import call
from chem_sets import SETS, DATA, IX

arg = lambda name, default=None: sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default
NQ = int(arg("--queries", 200))
ONLY = arg("--only").split(",") if arg("--only") else list(SETS)
K = 100


def bm25(src, q):
    return {"standard": {"query": {"multi_match": {"query": q, "fields": ["title", "content"]}},
                         "filter": {"term": {"source": src}}}}

def bm25_formula(src, q):
    return {"standard": {"query": {"multi_match": {"query": q, "fields": ["title", "content", "content.formula^2"]}},
                         "filter": {"term": {"source": src}}}}

def jina(src, q):
    return {"standard": {"query": {"semantic": {"field": "text_jina", "query": q}},
                         "filter": {"term": {"source": src}}}}

def rrf(*retrievers):
    return {"rrf": {"retrievers": list(retrievers), "rank_window_size": K}}

def formula_exact(src, q):
    return {"standard": {"query": {"term": {"formula_calc": {"value": q.strip()}}},
                         "filter": {"term": {"source": src}}}}

RETRIEVERS = {
    "bm25": lambda s, q: bm25(s, q),
    "bm25_formula": lambda s, q: bm25_formula(s, q),
    "jina": lambda s, q: jina(s, q),
    "hybrid": lambda s, q: rrf(bm25_formula(s, q), jina(s, q)),
    "enriched": lambda s, q: rrf(bm25_formula(s, q), jina(s, q), formula_exact(s, q)),
}


def search(src, name, q):
    body = {"retriever": RETRIEVERS[name](src, q), "size": K, "_source": False}
    return [h["_id"] for h in call("POST", f"/{IX}/_search", body)["hits"]["hits"]]


def metrics(ranked, rel):
    """ranked: list of doc ids; rel: {doc id: grade}."""
    dcg = sum(rel.get(d, 0) / math.log2(i + 2) for i, d in enumerate(ranked[:10]))
    ideal = sorted(rel.values(), reverse=True)[:10]
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(ideal))
    recall = len(set(ranked[:K]) & set(rel)) / len(rel)
    mrr = next((1 / (i + 1) for i, d in enumerate(ranked[:10]) if d in rel), 0.0)
    return dcg / idcg if idcg else 0.0, recall, mrr


results = {}
for key in ONLY:
    queries = {q["_id"]: q["text"] for q in map(json.loads, open(DATA / key / "queries.jsonl"))}
    qrels = defaultdict(dict)
    for r in map(json.loads, open(DATA / key / "qrels.jsonl")):
        qrels[r["query"]][f"{key}:{r['doc']}"] = r["grade"]
    qids = sorted(q for q in qrels if q in queries)
    random.Random(7).shuffle(qids)
    qids = qids[:NQ]
    results[key] = {"n_queries": len(qids)}
    for name in RETRIEVERS:
        if name == "enriched" and key != "coconut":
            continue
        with cf.ThreadPoolExecutor(8) as ex:
            runs = list(ex.map(lambda qid: search(key, name, queries[qid]), qids))
        m = [metrics(run, qrels[qid]) for run, qid in zip(runs, qids)]
        results[key][name] = {"ndcg@10": sum(x[0] for x in m) / len(m),
                              "recall@100": sum(x[1] for x in m) / len(m),
                              "mrr@10": sum(x[2] for x in m) / len(m)}
    print(f"{key} done ({len(qids)} queries)", flush=True)

(DATA / "eval_results.json").write_text(json.dumps(results, indent=1))
print(f"\n{'set':<11}{'queries':>8}  {'retriever':<13}{'nDCG@10':>9}{'R@100':>8}{'MRR@10':>8}")
for key, res in results.items():
    for name in RETRIEVERS:
        if name in res:
            m = res[name]
            print(f"{key:<11}{res['n_queries']:>8}  {name:<13}{m['ndcg@10']:>9.3f}{m['recall@100']:>8.3f}{m['mrr@10']:>8.3f}")
    print()
