"""Multi-model experiment, step 1: build a small, qrels-closed corpus and a formula-heavy query set.

Why a subset: SciBERT and ChemBERTa run on one e2-standard-4 CPU VM (~1.5 and ~3 docs/s, serialised), so the
full 127k-doc corpus would take ~34 h. This keeps every relevant document for the evaluated queries plus
distractors from the same sets, so the ranking task is realistic but the embedding bill is ~1 h.

Query kinds (kept separate in the report):
  coconut-formula   molecular formula  -> SMILES structure   (e.g. 'C14H20ClN3O4')
  chemrxiv-formula  natural-language question containing a specific formula (e.g. '...CsPbCl3 nanocrystals?')

Writes data/chem/multi/{corpus,queries,qrels}.jsonl. Doc/query ids are namespaced '<source>:<id>'.
  python 43_chem_multi_prepare.py [--coconut-queries 1200] [--chemrxiv-docs 1800] [--eval-coconut 60] [--eval-chemrxiv 60]
"""
import json, random, re, sys
from collections import defaultdict
from rdkit import Chem
from chem_sets import DATA

arg = lambda n, d: int(sys.argv[sys.argv.index(n) + 1]) if n in sys.argv else d
N_COCO_Q, N_CX_DOCS = arg("--coconut-queries", 1200), arg("--chemrxiv-docs", 1800)
EVAL_COCO, EVAL_CX = arg("--eval-coconut", 60), arg("--eval-chemrxiv", 60)
rng = random.Random(42)
OUT = DATA / "multi"; OUT.mkdir(exist_ok=True)
rd = lambda p: [json.loads(l) for l in open(p)]

# --- strict formula detector: >=2 real element symbols + a digit, oxidation states / assay IDs / ubiquitous gases removed
_pt = Chem.GetPeriodicTable(); EL = {_pt.GetElementSymbol(i) for i in range(1, 119)}
TOK = re.compile(r"(?<![A-Za-z0-9])((?:[A-Z][a-z]?\d*|\((?:[A-Z][a-z]?\d*)+\)\d*){2,})(?![a-z0-9])")
ROMAN = re.compile(r"\((?:I|II|III|IV|V|VI|VII|VIII)\)")
NOT_FORMULA = {"IC50", "EC50", "OPC3", "B56Y", "TIP3P", "TIP4P", "SPC", "HF"}
COMMON = {"CO2", "H2O", "CH4", "NO2", "N2", "O2", "H2", "O3", "NH3", "H2O2"}   # too generic to be 'formula-heavy'
def specific_formulas(t):
    out = []
    for m in TOK.finditer(ROMAN.sub("", t)):
        s = m.group(1); els = re.findall(r"[A-Z][a-z]?", s)
        if len(els) >= 2 and all(e in EL for e in els) and re.search(r"\d", s) and s not in NOT_FORMULA | COMMON and len(s) >= 4:
            out.append(s)
    return out

corpus, queries, qrels = {}, [], defaultdict(dict)

# --- coconut: whole formula groups, so the corpus is closed under the qrels
cq = {q["_id"]: q["text"] for q in rd(DATA / "coconut/queries.jsonl")}
cdocs = {d["_id"]: d for d in rd(DATA / "coconut/corpus.jsonl")}
groups = defaultdict(list)
for r in rd(DATA / "coconut/qrels.jsonl"):
    groups[r["query"]].append(r["doc"])
chosen = rng.sample(sorted(groups), N_COCO_Q)
eval_coco = set(chosen[:EVAL_COCO])
for qid in chosen:
    for d in groups[qid]:
        corpus[f"coconut:{d}"] = {"source": "coconut", **cdocs[d]}
        qrels[f"coconut:{qid}"][f"coconut:{d}"] = 1
    if qid in eval_coco:
        queries.append({"_id": f"coconut:{qid}", "kind": "coconut-formula", "text": cq[qid]})

# --- chemrxiv: formula-in-prose queries, their relevant docs, then random distractors
xq = {q["_id"]: q["text"] for q in rd(DATA / "chemrxiv/queries.jsonl")}
xdocs = {d["_id"]: d for d in rd(DATA / "chemrxiv/corpus.jsonl")}
xrel = {r["query"]: r["doc"] for r in rd(DATA / "chemrxiv/qrels.jsonl")}
cands = sorted(q for q in xq if q in xrel and specific_formulas(xq[q]))
print(f"chemrxiv queries with a specific formula: {len(cands)}")
picked = rng.sample(cands, min(EVAL_CX, len(cands)))
for qid in picked:
    corpus[f"chemrxiv:{xrel[qid]}"] = {"source": "chemrxiv", **xdocs[xrel[qid]]}
    qrels[f"chemrxiv:{qid}"][f"chemrxiv:{xrel[qid]}"] = 1
    queries.append({"_id": f"chemrxiv:{qid}", "kind": "chemrxiv-formula", "text": xq[qid]})
for d in rng.sample(sorted(xdocs), len(xdocs)):
    if sum(k.startswith("chemrxiv:") for k in corpus) >= N_CX_DOCS: break
    corpus.setdefault(f"chemrxiv:{d}", {"source": "chemrxiv", **xdocs[d]})

keep = {q["_id"] for q in queries}
with open(OUT / "corpus.jsonl", "w") as f:
    # eval-relevant docs first, so a partial index load is already usable
    rel = {d for q in keep for d in qrels[q]}
    for k in sorted(corpus, key=lambda k: k not in rel):
        f.write(json.dumps({**corpus[k], "_id": k}, ensure_ascii=False) + "\n")
with open(OUT / "queries.jsonl", "w") as f:
    for q in queries: f.write(json.dumps(q, ensure_ascii=False) + "\n")
with open(OUT / "qrels.jsonl", "w") as f:
    for q in keep:
        for d, g in qrels[q].items(): f.write(json.dumps({"query": q, "doc": d, "grade": g}) + "\n")
by = defaultdict(int)
for q in queries: by[q["kind"]] += 1
src = defaultdict(int)
for d in corpus.values(): src[d["source"]] += 1
print("queries:", dict(by), "| corpus:", dict(src), "total", len(corpus))
print("sample chemrxiv formula queries:")
for q in [q for q in queries if q["kind"] == "chemrxiv-formula"][:6]: print("  ", specific_formulas(q["text"]), q["text"][:100])
