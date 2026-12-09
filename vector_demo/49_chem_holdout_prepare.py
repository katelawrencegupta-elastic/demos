"""Larger hold-out, step 1: fresh queries that no earlier script evaluated or tuned on.

Three kinds, all disjoint from the 120 queries in data/chem/multi/queries.jsonl:
  chemrxiv-formula-fresh   the remaining ChemRxiv questions that pass the strict 'specific formula' filter (all of them)
  chemrxiv-common-formula  questions whose only formulas are ubiquitous gases/solvents (CO2, H2O, CH4, ...): a harder lexical case
  coconut-formula-fresh    N more molecular-formula queries whose SMILES documents are ALREADY in the index (no new embedding)
New documents (the relevant ChemRxiv paragraphs not yet indexed) go to data/chem/holdout/corpus_add.jsonl; index them with
  python 44_chem_multi_index.py --corpus data/chem/holdout/corpus_add.jsonl
Writes data/chem/holdout/{queries,qrels,corpus_add}.jsonl.
  python 49_chem_holdout_prepare.py [--coconut 300] [--common 100]
"""
import json, random, re, sys
from collections import defaultdict
from rdkit import Chem
from chem_sets import DATA

arg = lambda n, d: int(sys.argv[sys.argv.index(n) + 1]) if n in sys.argv else d
N_COCO, N_COMMON = arg("--coconut", 300), arg("--common", 100)
rng = random.Random(2024)
OUT = DATA / "holdout"; OUT.mkdir(exist_ok=True)
rd = lambda p: [json.loads(l) for l in open(p)]

# same detector as 43_chem_multi_prepare.py, plus a separate bucket for the ubiquitous formulas it excluded
_pt = Chem.GetPeriodicTable(); EL = {_pt.GetElementSymbol(i) for i in range(1, 119)}
TOK = re.compile(r"(?<![A-Za-z0-9])((?:[A-Z][a-z]?\d*|\((?:[A-Z][a-z]?\d*)+\)\d*){2,})(?![a-z0-9])")
ROMAN = re.compile(r"\((?:I|II|III|IV|V|VI|VII|VIII)\)")
NOT_FORMULA = {"IC50", "EC50", "OPC3", "B56Y", "TIP3P", "TIP4P", "SPC", "HF"}
COMMON = {"CO2", "H2O", "CH4", "NO2", "N2", "O2", "H2", "O3", "NH3", "H2O2"}
def formulas(t):
    out = []
    for m in TOK.finditer(ROMAN.sub("", t)):
        s = m.group(1); els = re.findall(r"[A-Z][a-z]?", s)
        if len(els) >= 2 and all(e in EL for e in els) and re.search(r"\d", s) and s not in NOT_FORMULA:
            out.append(s)
    return out
specific = lambda t: [f for f in formulas(t) if f not in COMMON and len(f) >= 4]
common_only = lambda t: bool(formulas(t)) and not specific(t) and any(f in COMMON for f in formulas(t))

used = {q["_id"] for q in rd(DATA / "multi/queries.jsonl")}
indexed = {d["_id"] for d in rd(DATA / "multi/corpus.jsonl")}
queries, qrels, add = [], defaultdict(dict), {}

# --- chemrxiv ---
xq = {q["_id"]: q["text"] for q in rd(DATA / "chemrxiv/queries.jsonl")}
xd = {d["_id"]: d for d in rd(DATA / "chemrxiv/corpus.jsonl")}
xrel = {r["query"]: r["doc"] for r in rd(DATA / "chemrxiv/qrels.jsonl")}
def take(qids, kind):
    for qid in qids:
        did = f"chemrxiv:{xrel[qid]}"
        queries.append({"_id": f"chemrxiv:{qid}", "kind": kind, "text": xq[qid]})
        qrels[f"chemrxiv:{qid}"][did] = 1
        if did not in indexed: add[did] = {"source": "chemrxiv", **xd[xrel[qid]], "_id": did}
fresh = sorted(q for q in xq if q in xrel and f"chemrxiv:{q}" not in used and specific(xq[q]))
take(fresh, "chemrxiv-formula-fresh")
common = sorted(q for q in xq if q in xrel and f"chemrxiv:{q}" not in used and common_only(xq[q]))
take(rng.sample(common, min(N_COMMON, len(common))), "chemrxiv-common-formula")

# --- coconut: complete formula groups already in the index, excluding the 60 evaluated before ---
cq = {q["_id"]: q["text"] for q in rd(DATA / "coconut/queries.jsonl")}
groups = defaultdict(list)
for r in rd(DATA / "coconut/qrels.jsonl"): groups[r["query"]].append(r["doc"])
free = sorted(q for q, ds in groups.items() if f"coconut:{q}" not in used and all(f"coconut:{d}" in indexed for d in ds))
for qid in rng.sample(free, min(N_COCO, len(free))):
    queries.append({"_id": f"coconut:{qid}", "kind": "coconut-formula-fresh", "text": cq[qid]})
    for d in groups[qid]: qrels[f"coconut:{qid}"][f"coconut:{d}"] = 1

for name, rows in (("queries", queries), ("corpus_add", list(add.values()))):
    with open(OUT / f"{name}.jsonl", "w") as f:
        for r in rows: f.write(json.dumps(r, ensure_ascii=False) + "\n")
with open(OUT / "qrels.jsonl", "w") as f:
    for q, ds in qrels.items():
        for d, g in ds.items(): f.write(json.dumps({"query": q, "doc": d, "grade": g}) + "\n")
by = defaultdict(int)
for q in queries: by[q["kind"]] += 1
print("fresh queries:", dict(by), "| documents to embed:", len(add), "| coconut groups still free:", len(free))
overlap = {q["_id"] for q in queries} & used
print("overlap with the 120 earlier queries:", len(overlap))
