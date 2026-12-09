"""Query routing on top of the normalized exact formula leg (chem_formula.normalize_formula, 52_chem_formula_rescore.py).

Router rule: if the WHOLE query parses as a molecular formula, use the exact formula_calc leg; otherwise use plain Jina + BM25.
Part 1  false-route scan: how often does a normal question or keyword query parse as a formula (all non-Coconut query files)?
Part 2  retrieval on the whole 127k chem-corpus, no source filter (a router would not know the source):
          fusion          RRF(bm25, jina)                      the stage 1/2 recommendation for questions
          equal3          RRF(bm25, jina, exact)               what 42_chem_eval.py called 'enriched'
          route_hard      parses -> exact only, else fusion
          route_soft_wN   parses -> RRF(bm25, jina, exact at weight N), else fusion  (N = 2, 4, 8, 16)
        Query sets: 300 fresh Coconut formulas (as given / as typed) and 190 ChemRxiv formula questions.
  .venv/bin/python 53_chem_formula_routing.py [--boot 5000]  -> data/chem/formula_routing_results.json
"""
import json, math, random, re, sys, concurrent.futures as cf
from collections import defaultdict
import numpy as np
from common import call
from chem_sets import DATA, IX, SETS
from chem_formula import normalize_formula

BOOT = int(sys.argv[sys.argv.index("--boot") + 1]) if "--boot" in sys.argv else 5000
K, W = 100, 50

# ---- part 1: false routes -------------------------------------------------------------------------------------------
fp = {}
for key in SETS:
    if key == "coconut": continue
    qs = [json.loads(l)["text"] for l in open(DATA / key / "queries.jsonl")]
    hit = [t for t in qs if normalize_formula(t)]
    # what a HARD route would return for them: formula_calc exists only on Coconut documents
    nh = [call("POST", f"/{IX}/_search", {"query": {"term": {"formula_calc": normalize_formula(t)}}, "size": 0, "track_total_hits": True})["hits"]["total"]["value"] for t in hit]
    fp[key] = {"queries": len(qs), "parsed_as_formula": len(hit), "examples": hit[:5], "exact_hits_for_them": nh[:5]}
for p in ("multi", "holdout"):
    qs = [json.loads(l) for l in open(DATA / p / "queries.jsonl")]
    qs = [q["text"] for q in qs if q["kind"].startswith("chemrxiv")]
    fp[f"chemrxiv formula-heavy ({p})"] = {"queries": len(qs), "parsed_as_formula": sum(bool(normalize_formula(t)) for t in qs), "examples": []}
print("false-route scan (whole query parses as a formula):")
for k, v in fp.items(): print(f"  {k:<36}{v['parsed_as_formula']:>4} / {v['queries']:<6}{v['examples']} exact hits: {v.get('exact_hits_for_them', '')}")

# ---- part 2 ---------------------------------------------------------------------------------------------------------
bm25 = lambda q: {"standard": {"query": {"match": {"content": q}}}}
jina = lambda q: {"standard": {"query": {"semantic": {"field": "text_jina", "query": q}}}}
exact = lambda v: {"standard": {"query": {"term": {"formula_calc": {"value": v}}}}}
rrf = lambda *r: {"rrf": {"retrievers": [x if "retriever" in x else {"retriever": x, "weight": 1.0} for x in r], "rank_window_size": K}}
wt = lambda r, w: {"retriever": r, "weight": float(w)}
def build(name, q):
    n = normalize_formula(q)
    fusion = rrf(bm25(q), jina(q))
    if name == "fusion": return fusion
    if name == "equal3": return rrf(bm25(q), jina(q), exact(n or q.strip()))
    if name == "route_hard": return exact(n) if n else fusion
    if name.startswith("route_soft_w"):
        return rrf(bm25(q), jina(q), wt(exact(n), name.rsplit("w", 1)[1])) if n else fusion
NAMES = ["fusion", "equal3", "route_hard", "route_soft_w2", "route_soft_w4", "route_soft_w8", "route_soft_w16"]

SUBS = str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")
def as_typed(text, rng):
    toks = re.findall(r"[A-Z][a-z]?\d*", text)
    if "." in text or not toks or "".join(toks) != text.replace("(", "").replace(")", ""): return text
    rng.shuffle(toks); s = "".join(toks); r = rng.random()
    if r < 0.34: return re.sub(r"\d+", lambda m: m.group().translate(SUBS), s)
    if r < 0.67 and len(toks) > 1:
        i = rng.randrange(1, len(toks)); return "".join(toks[:i]) + "." + "".join(toks[i:])
    return " ".join(toks)

rd = lambda p: [json.loads(l) for l in open(p)]
qs = {"coconut fresh 300": [q for q in rd(DATA / "holdout/queries.jsonl") if q["kind"] == "coconut-formula-fresh"],
      "chemrxiv formula questions 190": [q for p in ("multi", "holdout") for q in rd(DATA / p / "queries.jsonl") if q["kind"].startswith("chemrxiv")]}
qrels = defaultdict(dict)
for p in ("holdout", "multi"):
    for r in rd(DATA / p / "qrels.jsonl"): qrels[r["query"]][r["doc"]] = r["grade"]
rng = random.Random(5)
sets = {}
for g, lst in qs.items():
    sets[f"{g} | as given"] = [(q["_id"], q["text"]) for q in lst]
    if g.startswith("coconut"): sets[f"{g} | as typed"] = [(q["_id"], as_typed(q["text"], rng)) for q in lst]

def score(ids, rel):
    dcg = sum(rel.get(d, 0) / math.log2(i + 2) for i, d in enumerate(ids[:10]))
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(sorted(rel.values(), reverse=True)[:10]))
    return (dcg / idcg if idcg else 0.0, len(set(ids[:W]) & set(rel)) / len(rel))
def run(r): return [h["_id"] for h in call("POST", f"/{IX}/_search", {"retriever": r, "size": K, "_source": False}, timeout=600)["hits"]["hits"]]
jobs = [(s, qid, t, n) for s, lst in sets.items() for qid, t in lst for n in NAMES]
per = defaultdict(dict)
with cf.ThreadPoolExecutor(6) as ex:
    for (s, qid, t, n), sc in zip(jobs, ex.map(lambda j: score(run(build(j[3], j[2])), qrels[j[1]]), jobs)): per[(s, n)][qid] = sc

nrng = np.random.default_rng(7)
def ci(x):
    b = nrng.choice(x, size=(BOOT, len(x)), replace=True).mean(1)
    return float(x.mean()), float(np.percentile(b, 2.5)), float(np.percentile(b, 97.5))
out = {"index": IX, "bootstrap": BOOT, "false_routes": fp, "sets": {}}
for s, lst in sets.items():
    ids = [i for i, _ in lst]
    a = lambda n, k=0: np.array([per[(s, n)][i][k] for i in ids])
    res = {"n": len(ids), "routed": sum(bool(normalize_formula(t)) for _, t in lst), "configs": {}, "paired": {}}
    for n in NAMES: res["configs"][n] = {"ndcg@10": dict(zip(("mean", "lo", "hi"), ci(a(n)))), "recall@50": {"mean": float(a(n, 1).mean())}}
    for x, y in (("route_hard", "fusion"), ("route_soft_w8", "fusion"), ("route_soft_w8", "equal3"), ("route_hard", "route_soft_w8")):
        m, lo, hi = ci(a(x) - a(y)); res["paired"][f"{x} - {y}"] = {"diff": m, "lo": lo, "hi": hi, "significant": bool(lo > 0 or hi < 0)}
    out["sets"][s] = res
    print(f"\n=== {s} ({res['n']} queries, {res['routed']} routed) ===")
    for n, c in res["configs"].items(): d = c["ndcg@10"]; print(f"  {n:<15} nDCG@10 {d['mean']:.3f} [{d['lo']:.3f},{d['hi']:.3f}]  R@50 {c['recall@50']['mean']:.3f}")
    for k, v in res["paired"].items(): print(f"  {k}: {v['diff']:+.3f} [{v['lo']:+.3f},{v['hi']:+.3f}] {'*' if v['significant'] else '(CI includes 0)'}")
(DATA / "formula_routing_results.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
