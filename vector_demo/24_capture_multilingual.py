"""Multilingual step 3: score known-item search per language and method, capture examples, save data/multilingual_results.json.

Known-item search: each query was written (22_multilingual_generate.py) so ONE catalog product answers it. We check whether that
product's sku appears in the top 10. This measures retrieval of a known target, not general relevance, and the queries are LLM-written.
Part A: queries in each language against the ENGLISH catalog (1,254 products), one index per model.
Part B: queries against products-multilingual (one doc per product per language), with and without a language filter.
Needs ES_URL / ELASTIC_API_KEY. Stdlib only. Takes several minutes (about 3,500 searches, 8 threads).
"""
import json, pathlib, datetime
from concurrent.futures import ThreadPoolExecutor
from common import call

H = pathlib.Path(__file__).parent / "data"
D = json.loads((H / "multilingual.json").read_text())
LANGS, PRODUCTS = list(D["languages"]), D["products"]
K = 10
RERANKERS = {"rerank_v2_multilingual": ".jina-reranker-v2-base-multilingual", "rerank_v3": ".jina-reranker-v3"}

def bm25(q): return {"standard": {"query": {"match": {"description": q}}}}
def sem(field, q): return {"standard": {"query": {"semantic": {"field": field, "query": q}}}}
def rrf(r1, r2, w=20): return {"rrf": {"rank_window_size": w, "retrievers": [r1, r2]}}
def rerank(inner, q, iid, field="description"):
    return {"text_similarity_reranker": {"retriever": inner, "field": field, "inference_id": iid, "inference_text": q, "rank_window_size": 20}}

# ---- Part A: English catalog ----
A = {  # method -> (index, retriever builder)
 "bm25":   ("products-jina",       lambda q: bm25(q)),
 "elser":  ("products-elser",      lambda q: sem("description_semantic", q)),
 "jina":   ("products-jina",       lambda q: sem("description_semantic", q)),
 "openai": ("products-large-bbq",  lambda q: sem("description_semantic", q)),
 "hybrid": ("products-jina",       lambda q: rrf(bm25(q), sem("description_semantic", q))),
 **{k: ("products-jina", (lambda iid: lambda q: rerank(rrf(bm25(q), sem("description_semantic", q)), q, iid))(v)) for k, v in RERANKERS.items()},
}
def search(ix, retr, size=K, src=("sku",)):
    return call("POST", f"/{ix}/_search", {"size": size, "_source": list(src), "retriever": retr})["hits"]

def rank_of(hits, sku):
    for i, h in enumerate(hits["hits"]):
        if h["_source"]["sku"] == sku: return i + 1
    return None
def agg(ranks):
    n = len(ranks)
    return {"n": n, "hit1": round(sum(r == 1 for r in ranks) / n, 4), "recall10": round(sum(r is not None for r in ranks) / n, 4),
            "mrr10": round(sum(1 / r for r in ranks if r) / n, 4)}

def run_a(args):
    lang, p, method = args; ix, mk = A[method]; q = p["i18n"][lang]["query"]
    h = search(ix, mk(q)); return lang, method, rank_of(h, p["sku"]), h["total"]["value"]
jobs = [(l, p, m) for l in LANGS for p in PRODUCTS for m in A]
with ThreadPoolExecutor(8) as ex: out = list(ex.map(run_a, jobs))
crossling = {l: {} for l in LANGS}; zero = {l: 0 for l in LANGS}; nq = {l: 0 for l in LANGS}
for l in LANGS:
    for m in A:
        rows = [r for (ll, mm, r, t) in out if ll == l and mm == m]
        crossling[l][m] = agg(rows)
        if m == "bm25": zero[l] = sum(1 for (ll, mm, r, t) in out if ll == l and mm == "bm25" and t == 0); nq[l] = len(rows)

# ---- Part B: multilingual index ----
MIX = "products-multilingual"
def mf(lang=None): return {"term": {"language": lang}} if lang else None
def b_q(method, q, lang):
    flt = [{"term": {"language": lang}}] if lang else []
    s = {"standard": {"query": {"semantic": {"field": "summary_semantic", "query": q}}, **({"filter": flt} if flt else {})}}
    b = {"standard": {"query": {"match": {"summary": q}}, **({"filter": flt} if flt else {})}}
    return s if method == "semantic" else b if method == "bm25" else rrf(b, s)
def run_b(args):
    lang, p, method, filt = args; q = p["i18n"][lang]["query"]
    h = call("POST", f"/{MIX}/_search", {"size": K, "_source": ["sku", "language", "name"], "retriever": b_q(method, q, lang if filt else None)})["hits"]
    r = rank_of(h, p["sku"]); langs = [x["_source"]["language"] for x in h["hits"]]
    return lang, method, filt, r, (sum(x == lang for x in langs) / len(langs) if langs else None), h["total"]["value"], len({x["_source"]["sku"] for x in h["hits"]})
jobs_b = [(l, p, m, f) for l in LANGS for p in PRODUCTS for m in ("bm25", "semantic", "hybrid") for f in (True, False)]
with ThreadPoolExecutor(8) as ex: outb = list(ex.map(run_b, jobs_b))
def collapsed(q, n=K):    # one hit per product: collapse runs on the candidates of this request, so ask for more than n and keep the first n
    hs = call("POST", f"/{MIX}/_search", {"size": 50, "_source": ["sku", "language", "name"], "collapse": {"field": "sku"}, "query": {"semantic": {"field": "summary_semantic", "query": q}}})["hits"]
    return {"hits": hs["hits"][:n], "total": hs["total"]}
def run_c(args):
    lang, p = args; h = collapsed(p["i18n"][lang]["query"]); langs = [x["_source"]["language"] for x in h["hits"]]
    return lang, "semantic", "collapsed", rank_of(h, p["sku"]), sum(x == lang for x in langs) / len(langs), h["total"]["value"], len({x["_source"]["sku"] for x in h["hits"]})
with ThreadPoolExecutor(8) as ex: outb += list(ex.map(run_c, [(l, p) for l in LANGS for p in PRODUCTS]))
multi = {l: {} for l in LANGS}
for l in LANGS:
    for m in ("bm25", "semantic", "hybrid"):
        for f in (True, False, "collapsed") if m == "semantic" else (True, False):
            rows = [x for x in outb if x[0] == l and x[1] == m and x[2] == f]
            a = agg([x[3] for x in rows]); a["zero_hits"] = sum(x[5] == 0 for x in rows)
            same = [x[4] for x in rows if x[4] is not None]; a["same_language_share"] = round(sum(same) / len(same), 4) if same else None
            a["avg_distinct_products_top10"] = round(sum(x[6] for x in rows) / len(rows), 2)
            multi[l][f"{m}_{'collapsed' if f == 'collapsed' else 'filtered' if f else 'open'}"] = a

# ---- examples: the FIRST THREE products in the sample (not selected for how they perform) ----
def top(ix, retr, n=3): return [{"sku": h["_source"]["sku"], "name": h["_source"].get("name"), "language": h["_source"].get("language")} for h in search(ix, retr, n, ("sku", "name", "language"))["hits"]]
examples = []
for p in PRODUCTS[:3]:
    ex_ = {"sku": p["sku"], "english_name": p["english_name"], "category": p["category"], "langs": {}}
    for l in LANGS:
        q = p["i18n"][l]["query"]
        ex_["langs"][l] = {"query": q, "target_name": p["i18n"][l]["name"],
            "bm25": top("products-jina", bm25(q)), "elser": top("products-elser", sem("description_semantic", q)),
            "jina": top("products-jina", sem("description_semantic", q)), "openai": top("products-large-bbq", sem("description_semantic", q)),
            "multi_open": top(MIX, b_q("semantic", q, None)), "multi_filtered": top(MIX, b_q("semantic", q, l)),
            "multi_collapsed": [{"sku": h["_source"]["sku"], "name": h["_source"]["name"], "language": h["_source"]["language"]} for h in collapsed(q, 3)["hits"]]}
    examples.append(ex_)

models = {}
for iid in [".elser-2-elastic", ".jina-embeddings-v5-text-small", ".openai-text-embedding-3-large", ".jina-reranker-v2-base-multilingual", ".jina-reranker-v3"]:
    e = call("GET", f"/_inference/{iid}")["endpoints"][0]; ss = e.get("service_settings", {})
    models[iid] = {"task_type": e["task_type"], "service": e["service"], "model_id": ss.get("model_id"), "dimensions": ss.get("dimensions")}
R = {"captured": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "k": K, "llm": D["llm"], "languages": D["languages"],
     "n_products": len(PRODUCTS), "catalog_size": call("GET", "/products-jina/_count")["count"], "multi_docs": call("GET", f"/{MIX}/_count")["count"],
     "crossling": crossling, "bm25_zero_hit_queries": {l: {"zero": zero[l], "of": nq[l]} for l in LANGS}, "multi": multi, "examples": examples, "models": models,
     "rerankers": RERANKERS}
(H / "multilingual_results.json").write_text(json.dumps(R, ensure_ascii=False, indent=1))
for l in LANGS: print(l, {m: crossling[l][m]["mrr10"] for m in A}, "bm25 zero-hit", zero[l], "/", nq[l])
