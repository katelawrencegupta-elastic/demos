"""LTR step 5: run the LIVE walkthrough calls and merge the real responses into data/ltr_results.json.
Run after 19_ltr_train_eval.py. Needs ES_URL / ELASTIC_API_KEY. Uses the stdlib only (no venv needed)."""
import json, pathlib, urllib.request, urllib.error
from common import call, ES, KEY
F = pathlib.Path(__file__).parent / "data" / "ltr_results.json"
R = json.loads(F.read_text())
IX, POOL = R["meta"]["index"], R["meta"]["pool"]
W = R["blend_weights"]
SRC = ["sku", "name", "subcategory", "rating", "units_sold", "return_rate"]

def rrf(q):
    return {"rrf": {"rank_window_size": POOL, "retrievers": [
        {"standard": {"query": {"match": {"description": q}}}},
        {"standard": {"query": {"semantic": {"field": "description_semantic", "query": q}}}}]}}
def blend_body(q):
    fns = [{"field_value_factor": {"field": "units_sold", "modifier": "ln1p", "missing": 0}, "weight": W["units_ln1p"]},
           {"field_value_factor": {"field": "rating", "missing": 0}, "weight": W["rating"]}]
    return {"size": 5, "_source": SRC, "retriever": {"rescorer": {"retriever": rrf(q), "rescore": {"window_size": POOL, "query": {
        "rescore_query": {"function_score": {"query": {"match_all": {}}, "functions": fns, "score_mode": "sum", "boost_mode": "replace"}},
        "query_weight": 1, "rescore_query_weight": 1, "score_mode": "total"}}}}}
def ltr_body(q):
    return {"size": 5, "_source": SRC, "retriever": {"rescorer": {"retriever": rrf(q), "rescore": {"window_size": POOL,
        "learning_to_rank": {"model_id": "demo-products-ltr", "params": {"query_text": q}}}}}}
def hits(r): return {"took": r["took"], "hits": [{"sku": h["_source"]["sku"], "name": h["_source"]["name"], "sub": h["_source"].get("subcategory"),
                     "rating": h["_source"]["rating"], "units": h["_source"].get("units_sold", 0), "score": round(h["_score"], 4)} for h in r["hits"]["hits"]]}
def raw(method, path, body=None):                        # keep the real HTTP status + error body, which call() would turn into an exit
    req = urllib.request.Request(ES + path, data=json.dumps(body).encode() if body else None, method=method,
                                 headers={"Authorization": f"ApiKey {KEY}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")

live = {"queries": {}}
for f in R["featured"]:
    q = f["query"]
    base = call("POST", f"/{IX}/_search", {"size": 5, "_source": SRC, "retriever": rrf(q)})
    live["queries"][q] = {"hybrid": hits(base), "blend": hits(call("POST", f"/{IX}/_search", blend_body(q)))}
s, b = raw("GET", "/_ml/trained_models"); live["ml_api"] = {"status": s, "body": b}
q0 = R["featured"][0]["query"]
s, b = raw("POST", f"/{IX}/_search", ltr_body(q0)); live["ltr_rescorer"] = {"status": s, "reason": (b.get("error") or {}).get("reason"), "type": (b.get("error") or {}).get("type")}
s, b = raw("GET", "/_ml/info"); live["ml_info"] = {"status": s, "reason": (b.get("error") or {}).get("reason")}
live["enriched"] = call("POST", f"/{IX}/_search", {"size": 3, "_source": ["sku", "name", "units_sold", "return_rate", "rating"], "sort": [{"units_sold": "desc"}], "query": {"match_all": {}}})["hits"]["hits"]
live["enriched"] = [h["_source"] for h in live["enriched"]]
R["live"] = live
F.write_text(json.dumps(R, ensure_ascii=False, indent=1))
print("ml_api", live["ml_api"]["status"], "| ltr_rescorer", live["ltr_rescorer"]["status"], live["ltr_rescorer"]["reason"], "| queries", len(live["queries"]))
