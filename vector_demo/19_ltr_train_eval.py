"""LTR step 3: train an XGBoost ranker, compare it with the current hybrid order and a hand-weighted live boost, save results.

Run with the project venv (xgboost 1.7.x, the version Eland/Elastic LTR supports):
    .venv/bin/python 19_ltr_train_eval.py
Needs ES_URL / ELASTIC_API_KEY (via .env) for the LIVE evaluation of the hand-weighted boost on held-out queries.
Writes data/ltr_results.json (for the walkthrough) and data/ltr_xgb.json (the model, for ltr_upload_eland.py).
"""
import json, math, random, pathlib, itertools, datetime
import numpy as np
from xgboost import XGBRanker
from common import call

H = pathlib.Path(__file__).parent / "data"
DS = json.loads((H / "ltr_dataset.json").read_text())
META, DATA = DS["meta"], DS["data"]
FN = META["feature_names"]
K = 10
SEED = 11

def dcg(grades): return sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(grades[:K]))
def ndcg(order, grade):          # order: list of skus; grade: {sku: grade}; ideal taken over the same 30-candidate pool
    ideal = dcg(sorted(grade.values(), reverse=True))
    return dcg([grade[s] for s in order]) / ideal if ideal else 0.0
G = lambda d: {c["sku"]: c["grade"] for c in d["candidates"]}
X = lambda d: np.array([[c["features"][f] for f in FN] for c in d["candidates"]], dtype=float)
skus = lambda d: [c["sku"] for c in d["candidates"]]

# ---- split by QUERY (a query is never in both train and test) ----
rng = random.Random(SEED); idx = list(range(len(DATA))); rng.shuffle(idx)
n_test = round(len(DATA) * 0.25)
test_i, train_i = sorted(idx[:n_test]), sorted(idx[n_test:])

def fit(train):
    Xtr = np.vstack([X(d) for d in train]); ytr = np.concatenate([[c["grade"] for c in d["candidates"]] for d in train])
    qid = np.concatenate([[i] * len(d["candidates"]) for i, d in enumerate(train)])
    m = XGBRanker(objective="rank:ndcg", n_estimators=120, max_depth=4, learning_rate=0.1, subsample=0.9, colsample_bytree=0.9, random_state=SEED, tree_method="hist")
    m.fit(Xtr, ytr, qid=qid)
    return m
def xgb_order(m, d): s = m.predict(X(d)); return [skus(d)[i] for i in np.argsort(-s, kind="stable")]
def base_order(d): return skus(d)          # candidates are stored in hybrid (RRF) order

# ---- hand-weighted blend (what you'd do WITHOUT learning): rrf + a*ln(1+units) + b*rating ----
def blend_order(d, a, b):
    sc = [c["rrf_score"] + a * math.log1p(c["features"]["units_sold"]) + b * c["features"]["rating"] for c in d["candidates"]]
    return [skus(d)[i] for i in np.argsort(-np.array(sc), kind="stable")]
GRID_A = [0, 0.0005, 0.001, 0.002, 0.004, 0.008, 0.016]; GRID_B = [0, 0.001, 0.002, 0.004, 0.008, 0.016, 0.03, 0.06]
def tune_blend(train):
    return max(itertools.product(GRID_A, GRID_B), key=lambda ab: np.mean([ndcg(blend_order(d, *ab), G(d)) for d in train]))

# ---- headline: held-out split ----
train, test = [DATA[i] for i in train_i], [DATA[i] for i in test_i]
model = fit(train)
a, b = tune_blend(train)
per_q = []
for d in test:
    per_q.append({"query": d["query"], "baseline": ndcg(base_order(d), G(d)), "blend_local": ndcg(blend_order(d, a, b), G(d)), "xgb": ndcg(xgb_order(model, d), G(d))})

# ---- LIVE: run the hand-weighted boost on the cluster (retriever.rescorer) and score it with the same judgments ----
def live_blend(q, a, b):
    rrf = {"rrf": {"rank_window_size": META["pool"], "retrievers": [
        {"standard": {"query": {"match": {"description": q}}}},
        {"standard": {"query": {"semantic": {"field": "description_semantic", "query": q}}}}]}}
    fns = [{"field_value_factor": {"field": "units_sold", "modifier": "ln1p", "missing": 0}, "weight": a},
           {"field_value_factor": {"field": "rating", "missing": 0}, "weight": b}]
    body = {"size": META["pool"], "_source": ["sku"], "retriever": {"rescorer": {"retriever": rrf, "rescore": {"window_size": META["pool"], "query": {
        "rescore_query": {"function_score": {"query": {"match_all": {}}, "functions": fns, "score_mode": "sum", "boost_mode": "replace"}},
        "query_weight": 1, "rescore_query_weight": 1, "score_mode": "total"}}}}}
    return [h["_source"]["sku"] for h in call("POST", f"/{META['index']}/_search", body)["hits"]["hits"]]
for pq, d in zip(per_q, test):
    live = live_blend(d["query"], a, b)
    assert set(live) == set(skus(d)), "live candidate pool changed since the dataset was built; rerun 18_ltr_build_dataset.py"
    pq["blend_live"] = ndcg(live, G(d)); pq["_live_order"] = live

# ---- robustness: 5-fold CV by query (every query held out once); blend re-tuned inside each fold ----
folds = [idx[i::5] for i in range(5)]; cv = {"baseline": [], "blend": [], "xgb": []}
for f in folds:
    te = [DATA[i] for i in f]; tr = [DATA[i] for i in idx if i not in set(f)]
    m = fit(tr); ab = tune_blend(tr)
    cv["baseline"] += [ndcg(base_order(d), G(d)) for d in te]; cv["blend"] += [ndcg(blend_order(d, *ab), G(d)) for d in te]; cv["xgb"] += [ndcg(xgb_order(m, d), G(d)) for d in te]

# ---- featured queries: best / median / worst XGB gain among HELD-OUT queries (not cherry-picked) ----
order = sorted(range(len(test)), key=lambda i: per_q[i]["xgb"] - per_q[i]["baseline"])
picks = {"largest gain": order[-1], "median gain": order[len(order) // 2], "smallest gain": order[0]}
def show(d, ordr, n=5):
    by = {c["sku"]: c for c in d["candidates"]}
    return [{"sku": s, "name": by[s]["name"], "sub": by[s]["sub"], "grade": by[s]["grade"], "rating": by[s]["features"]["rating"], "units": int(by[s]["features"]["units_sold"]), "price": by[s]["features"]["price"]} for s in ordr[:n]]
featured = []
for label_, i in picks.items():
    d = test[i]
    featured.append({"label": label_, "query": d["query"], "ndcg": {k: round(per_q[i][k], 3) for k in ("baseline", "blend_live", "xgb")},
                     "baseline": show(d, base_order(d)), "blend": show(d, per_q[i]["_live_order"]), "xgb": show(d, xgb_order(model, d))})

imp = model.get_booster().get_score(importance_type="gain"); tot = sum(imp.values()) or 1
names = {f"f{i}": n for i, n in enumerate(FN)}
importance = sorted(({"feature": names.get(k, k), "share": round(v / tot, 4)} for k, v in imp.items()), key=lambda x: -x["share"])
model.save_model(str(H / "ltr_xgb.json"))

# ---- what Eland would upload (serialised locally; the upload itself needs a cluster that exposes PUT _ml/trained_models) ----
eland_info = {}
try:
    from eland.ml.transformers import get_model_transformer
    t = get_model_transformer(model, feature_names=FN).transform()
    blob = t.serialize_and_compress_model()
    eland_info = {"trees": int(model.get_booster().num_boosted_rounds()), "compressed_bytes": len(blob.encode() if isinstance(blob, str) else blob), "eland_serialised_ok": True}
except Exception as e:
    eland_info = {"eland_serialised_ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}

m = lambda k, rows: round(float(np.mean([r[k] for r in rows])), 4)
R = {"captured": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "meta": META, "k": K,
     "split": {"train_queries": len(train), "test_queries": len(test), "seed": SEED},
     "blend_weights": {"units_ln1p": a, "rating": b, "tuned_on": "training queries only"},
     "heldout": {"baseline": m("baseline", per_q), "blend_live": m("blend_live", per_q), "blend_local": m("blend_local", per_q), "xgb": m("xgb", per_q)},
     "heldout_wins": {"xgb_vs_baseline": sum(r["xgb"] > r["baseline"] + 1e-9 for r in per_q), "xgb_ties": sum(abs(r["xgb"] - r["baseline"]) <= 1e-9 for r in per_q),
                      "xgb_losses": sum(r["xgb"] < r["baseline"] - 1e-9 for r in per_q), "blend_vs_baseline_wins": sum(r["blend_live"] > r["baseline"] + 1e-9 for r in per_q),
                      "blend_losses": sum(r["blend_live"] < r["baseline"] - 1e-9 for r in per_q)},
     "cv5": {k: {"mean": round(float(np.mean(v)), 4), "sd": round(float(np.std(v)), 4)} for k, v in cv.items()},
     "importance": importance, "featured": featured, "eland": eland_info,
     "per_query": [{k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items() if not k.startswith("_")} for r in per_q],
     "model": {"objective": "rank:ndcg", "n_estimators": 120, "max_depth": 4, "learning_rate": 0.1}}
(H / "ltr_results.json").write_text(json.dumps(R, ensure_ascii=False, indent=1))
print("held-out NDCG@10:", R["heldout"], "| wins/ties/losses xgb:", R["heldout_wins"]["xgb_vs_baseline"], R["heldout_wins"]["xgb_ties"], R["heldout_wins"]["xgb_losses"])
print("5-fold CV:", {k: v["mean"] for k, v in R["cv5"].items()}, "| blend weights", R["blend_weights"])
print("importance:", importance[:5]); print("eland:", eland_info)
