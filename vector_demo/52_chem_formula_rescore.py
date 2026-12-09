"""Re-score Coconut formula->SMILES search with a normalized exact-match leg (chem_formula.normalize_formula).

Index side is unchanged: chem-corpus.formula_calc already holds RDKit's formula for each Coconut SMILES.
Query side: the typed formula is normalized to the same canonical form before the term query.
Rungs (all on source=coconut, K=100, RRF as in 42_chem_eval.py):
  bm25f          BM25 with the chem_formula subfield          jina        Jina semantic
  exact_raw      term on formula_calc, query as typed         exact_norm  term on formula_calc, normalize_formula(query)
  enriched_raw   RRF(bm25f, jina, exact_raw)  (what stage 1 used)    enriched_norm  RRF(bm25f, jina, exact_norm)
Query forms: "as given" (dataset text) and "as typed" (same formulas with reordered elements, unicode subscripts, spaces,
or a dotted split, seeded) to show what normalization is for.
Groups: 300 fresh Coconut queries (49_chem_holdout_prepare.py) and the original 60 (43_chem_multi_prepare.py).
  .venv/bin/python 52_chem_formula_rescore.py [--boot 5000]   -> data/chem/formula_rescore_results.json
"""
import json, math, random, re, sys, concurrent.futures as cf
from collections import defaultdict
import numpy as np
from common import call
from chem_sets import DATA, IX
from chem_formula import normalize_formula

BOOT = int(sys.argv[sys.argv.index("--boot") + 1]) if "--boot" in sys.argv else 5000
K, W = 100, 50
f = lambda src="coconut": {"term": {"source": src}}
bm25f = lambda q: {"standard": {"query": {"multi_match": {"query": q, "fields": ["title", "content", "content.formula^2"]}}, "filter": f()}}
jina = lambda q: {"standard": {"query": {"semantic": {"field": "text_jina", "query": q}}, "filter": f()}}
exact = lambda v: {"standard": {"query": {"term": {"formula_calc": {"value": v}}}, "filter": f()}}
rrf = lambda *r: {"rrf": {"retrievers": list(r), "rank_window_size": K}}

def build(name, q):
    n = normalize_formula(q)
    if name == "bm25f": return bm25f(q)
    if name == "jina": return jina(q)
    if name == "exact_raw": return exact(q.strip())
    if name == "exact_norm": return exact(n or q.strip())           # unparseable text falls back to the raw string
    if name == "enriched_raw": return rrf(bm25f(q), jina(q), exact(q.strip()))
    if name == "enriched_norm": return rrf(bm25f(q), jina(q), exact(n or q.strip()))
NAMES = ["bm25f", "jina", "exact_raw", "exact_norm", "enriched_raw", "enriched_norm"]

SUBS = str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")
def as_typed(text, rng):
    """Same formula, written the way people write it: shuffled element order, subscripts, spaces, or a dot split."""
    toks = re.findall(r"[A-Z][a-z]?\d*", text)
    if "." in text or not toks or "".join(toks) != text.replace("(", "").replace(")", ""): return text   # keep salts/groups as is
    rng.shuffle(toks); s = "".join(toks); r = rng.random()
    if r < 0.34: return re.sub(r"\d+", lambda m: m.group().translate(SUBS), s)
    if r < 0.67 and len(toks) > 1:
        i = rng.randrange(1, len(toks)); return "".join(toks[:i]) + "." + "".join(toks[i:])
    return " ".join(toks)

rd = lambda p: [json.loads(l) for l in open(p)]
hold = [q for q in rd(DATA / "holdout/queries.jsonl") if q["kind"] == "coconut-formula-fresh"]
orig = [q for q in rd(DATA / "multi/queries.jsonl") if q["kind"] == "coconut-formula"]
qrels = defaultdict(dict)
for p in ("holdout", "multi"):
    for r in rd(DATA / p / "qrels.jsonl"):
        if r["query"].startswith("coconut:"): qrels[r["query"]][r["doc"]] = r["grade"]
rng = random.Random(5)
GROUPS = {"fresh 300": hold, "original 60": orig}
items = [(g, form, q) for g, qs in GROUPS.items() for form in ("as given", "as typed") for q in qs]
text_of = {}
for g, form, q in items: text_of[(g, form, q["_id"])] = q["text"] if form == "as given" else as_typed(q["text"], rng)

def score(ids, rel):
    dcg = sum(rel.get(d, 0) / math.log2(i + 2) for i, d in enumerate(ids[:10]))
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(sorted(rel.values(), reverse=True)[:10]))
    return (dcg / idcg if idcg else 0.0, next((1 / (i + 1) for i, d in enumerate(ids[:10]) if d in rel), 0.0),
            len(set(ids[:W]) & set(rel)) / len(rel))
def run(r): return [h["_id"] for h in call("POST", f"/{IX}/_search", {"retriever": r, "size": K, "_source": False}, timeout=600)["hits"]["hits"]]
jobs = [(g, form, q, n) for g, form, q in items for n in NAMES]
def work(j):
    g, form, q, n = j; t = text_of[(g, form, q["_id"])]
    return score(run(build(n, t)), qrels[q["_id"]])
per = defaultdict(dict)
with cf.ThreadPoolExecutor(6) as ex:
    for (g, form, q, n), sc in zip(jobs, ex.map(work, jobs)): per[(g, form, n)][q["_id"]] = sc

nrng = np.random.default_rng(7)
def ci(x):
    b = nrng.choice(x, size=(BOOT, len(x)), replace=True).mean(1)
    return float(x.mean()), float(np.percentile(b, 2.5)), float(np.percentile(b, 97.5))
out = {"index": IX, "bootstrap": BOOT, "groups": {}, "examples": []}
parsed = {k: sum(normalize_formula(t) is not None for kk, t in text_of.items() if kk[:2] == k) for k in {(g, f_) for g, f_, _ in items}}
for g, qs in GROUPS.items():
    for form in ("as given", "as typed"):
        a = lambda n, i=0: np.array([per[(g, form, n)][q["_id"]][i] for q in qs])
        res = {"n": len(qs), "configs": {n: {m: dict(zip(("mean", "lo", "hi"), ci(a(n, i)))) for i, m in enumerate(("ndcg@10", "mrr@10", "recall@50"))} for n in NAMES}, "paired": {}}
        for x, y in (("exact_norm", "exact_raw"), ("enriched_norm", "enriched_raw"), ("enriched_norm", "jina"), ("enriched_raw", "jina")):
            m, lo, hi = ci(a(x) - a(y)); res["paired"][f"{x} - {y}"] = {"diff": m, "lo": lo, "hi": hi, "significant": bool(lo > 0 or hi < 0)}
        res["parsed"] = parsed[(g, form)]
        out["groups"][f"{g} | {form}"] = res
        print(f"\n=== {g}, {form} ({len(qs)} queries; {res['parsed']} parse) ===")
        for n, c in res["configs"].items():
            d = c["ndcg@10"]; print(f"  {n:<14} nDCG@10 {d['mean']:.3f} [{d['lo']:.3f},{d['hi']:.3f}]  R@50 {c['recall@50']['mean']:.3f}")
        for k, v in res["paired"].items(): print(f"  {k}: {v['diff']:+.3f} [{v['lo']:+.3f},{v['hi']:+.3f}] {'*' if v['significant'] else '(CI includes 0)'}")
for (g, form, qid), t in list(text_of.items()):
    if form == "as typed" and t != next(q["text"] for q in GROUPS[g] if q["_id"] == qid) and len(out["examples"]) < 6:
        out["examples"].append({"typed": t, "normalized": normalize_formula(t)})
(DATA / "formula_rescore_results.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
print("\nexamples:", out["examples"])
