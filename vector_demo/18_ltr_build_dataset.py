"""LTR step 2: build the training set for Learning to Rank from the live cluster.

For each shopper query:
  1. candidates = top-30 of the demo's hybrid retriever (BM25 + semantic, RRF) on products-jina
  2. features   = the same feature queries an Elastic LTR model would use (see FEATURES), run on the cluster
  3. grade 0-3  = SIMULATED shopper behaviour (see label()). There are no real click logs in this demo.

Writes data/ltr_dataset.json. Needs the .venv only for numpy-free work: this script uses the stdlib.
"""
import json, math, random, pathlib
from concurrent.futures import ThreadPoolExecutor
from common import call

IX, POOL = "products-jina", 30
OUT = pathlib.Path(__file__).parent / "data" / "ltr_dataset.json"

QUERIES = [
 # outdoor & camping
 "lightweight shelter for two people backpacking", "stay warm in a tent in winter", "cook dinner on the trail", "sleep outside without a tent",
 "keep my feet dry on a rainy hike", "clean drinking water from a stream", "see in the dark while camping", "protect my knees on steep descents",
 # kitchen
 "make café-quality drinks at home", "brew coffee without a machine", "crispy food without deep frying", "chop vegetables safely and quickly",
 "bake bread for the family", "boil water fast for tea", "prep meals for the whole week", "smoothies for breakfast every day",
 # running & fitness
 "gift for someone who just started running", "track my heart rate during workouts", "strength training in a small apartment", "recover sore muscles after a race",
 "stay hydrated on long trail runs", "indoor cycling when it rains", "start swimming laps for fitness", "yoga at home without slipping",
 # home office
 "work from home without wrecking my back", "protect my laptop and desk setup ergonomically", "reduce noise while working in an open office", "stand while working",
 "type comfortably all day", "video calls that look professional", "tidy the cables behind my desk", "light for late-night reading at my desk",
 # smart home
 "know when someone is at my front door while I'm away", "keep pipes from flooding the basement", "lock my door without keys", "air quality for allergies",
 "clean floors automatically", "lower my heating bill automatically", "warn me about fire while I sleep", "see my yard from my phone",
 # bike
 "stop my bike from being stolen", "quiet gear for early morning rides", "carry groceries on my bike", "protect my head when commuting by bike",
 "ride safely at night", "fix a flat on the road", "comfortable seat for long rides", "track my ride distance and speed",
 # audio & electronics
 "waterproof speaker for the beach", "block out noise on a flight", "read for hours without eye strain", "film my mountain bike rides",
 "charge my phone on a long hike", "movie night sound for the living room", "run with wireless earbuds that stay in", "aerial photos of my property",
 # home & garden
 "grill dinner for a crowd", "grow herbs indoors in winter", "cosier bedroom for better sleep", "organise a cluttered closet",
 # pets
 "keep my dog entertained while I'm at work", "feed my cat while I'm away for the weekend", "track my dog if he runs off", "comfortable bed for an old dog",
 # baby & kids
 "baby monitor with video and temperature", "gift for a new parent", "safe seat for a newborn car ride", "get my kid into science",
 # beauty & personal care
 "trim my beard neatly", "protect my skin on a long run", "relieve tight shoulders after sitting", "healthier teeth with less effort",
 # travel
 "carry-on bag that fits overhead bins", "something to help me sleep on a plane", "keep drinks cold all day on the road", "pack more into one suitcase",
]

# What an Elastic LTR model would extract at query time. query_text is bound to the user's query.
FEATURES = [
 ("bm25_description", {"match": {"description": "{{q}}"}}),
 ("bm25_name",        {"match": {"name": "{{q}}"}}),
 ("semantic_jina",    {"semantic": {"field": "description_semantic", "query": "{{q}}"}}),
 ("rating",           {"function_score": {"query": {"match_all": {}}, "field_value_factor": {"field": "rating", "missing": 0}, "boost_mode": "replace"}}),
 ("price",            {"function_score": {"query": {"match_all": {}}, "field_value_factor": {"field": "price", "missing": 0}, "boost_mode": "replace"}}),
 ("units_sold",       {"function_score": {"query": {"match_all": {}}, "field_value_factor": {"field": "units_sold", "missing": 0}, "boost_mode": "replace"}}),
 ("return_rate",      {"function_score": {"query": {"match_all": {}}, "field_value_factor": {"field": "return_rate", "missing": 0}, "boost_mode": "replace"}}),
]

def sub(node, q):
    if isinstance(node, dict): return {k: sub(v, q) for k, v in node.items()}
    if isinstance(node, list): return [sub(v, q) for v in node]
    return q if node == "{{q}}" else node

def candidates(q):
    rrf = {"rrf": {"rank_window_size": POOL, "retrievers": [
        {"standard": {"query": {"match": {"description": q}}}},
        {"standard": {"query": {"semantic": {"field": "description_semantic", "query": q}}}}]}}
    r = call("POST", f"/{IX}/_search", {"size": POOL, "_source": ["sku", "name", "category", "subcategory"], "retriever": rrf})
    return [{"sku": h["_source"]["sku"], "name": h["_source"]["name"], "category": h["_source"]["category"],
             "sub": h["_source"].get("subcategory"), "rrf_rank": i + 1, "rrf_score": h["_score"]} for i, h in enumerate(r["hits"]["hits"])]

def feature_values(q, skus):
    """Each feature = score of its query on the candidate set (0 when it does not match), exactly as LTR extracts it."""
    out = {s: {} for s in skus}
    for name, query in FEATURES:
        r = call("POST", f"/{IX}/_search", {"size": len(skus), "_source": False, "fields": ["sku"],
            "query": {"bool": {"filter": [{"terms": {"sku": skus}}], "must": [sub(query, q)]}}})
        got = {h["fields"]["sku"][0]: h["_score"] for h in r["hits"]["hits"]}
        for s in skus: out[s][name] = got.get(s, 0.0)
    return out

def topical(q, skus):
    """Independent relevance signal for the simulated labels: OpenAI 3-large embeddings (a different model from the jina feature)."""
    r = call("POST", "/products-large-bbq/_search", {"size": len(skus), "_source": False, "fields": ["sku"],
        "query": {"bool": {"filter": [{"terms": {"sku": skus}}], "must": [{"semantic": {"field": "description_semantic", "query": q}}]}}})
    return {h["fields"]["sku"][0]: h["_score"] for h in r["hits"]["hits"]}

def z(vals):
    m = sum(vals) / len(vals); sd = (sum((v - m) ** 2 for v in vals) / len(vals)) ** 0.5 or 1.0
    return [(v - m) / sd for v in vals]

def build(q):
    cands = candidates(q)
    skus = [c["sku"] for c in cands]
    fv, tp = feature_values(q, skus), topical(q, skus)
    for c in cands: c["features"] = fv[c["sku"]]; c["topical"] = tp.get(c["sku"], 0.0)
    return {"query": q, "candidates": cands}

def label(rows, rng):
    """SIMULATED shopper behaviour. Utility = topical fit (from a second embedding model) + rating + popularity - returns, plus noise.
    Real deployments replace this with click/purchase logs or human judgments."""
    tz = z([c["topical"] for c in rows["candidates"]])
    for c, t in zip(rows["candidates"], tz):
        f = c["features"]
        u = 1.0 * t + 0.6 * (f["rating"] - 4.3) / 0.35 + 0.5 * (math.log1p(f["units_sold"]) - 3.0) / 1.5 - 0.5 * (f["return_rate"] - 0.04) / 0.03 + rng.gauss(0, 0.45)
        c["utility"] = round(u, 4)
        c["grade"] = 3 if u > 1.6 else 2 if u > 0.8 else 1 if u > 0.0 else 0

if __name__ == "__main__":
    rng = random.Random(7)
    with ThreadPoolExecutor(6) as ex: data = list(ex.map(build, QUERIES))
    for d in data: label(d, rng)
    grades = [c["grade"] for d in data for c in d["candidates"]]
    meta = {"index": IX, "pool": POOL, "queries": len(data), "rows": len(grades), "feature_names": [n for n, _ in FEATURES],
            "feature_queries": {n: q for n, q in FEATURES}, "grade_counts": {g: grades.count(g) for g in range(4)},
            "label_source": "simulated shopper behaviour (utility = topical fit + rating + popularity - returns + noise); no real click logs"}
    OUT.write_text(json.dumps({"meta": meta, "data": data}, ensure_ascii=False))
    print(json.dumps(meta["grade_counts"]), "rows", meta["rows"], "->", OUT.name)
