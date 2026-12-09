"""Hybrid-search showcase: what does adding lexical (BM25) search to the semantic retrievers do to relevancy?

Reads data/chem/multi/results.json (from 45_chem_multi_eval.py), so run that first. Produces:

  1. THE LADDER   each rung adds one ingredient; the table shows the metric change from adding BM25 to the
                  semantic fusion (rrf3 -> rrf4), with and without the Jina reranker.
  2. WHO BM25 HELPS AND HURTS   per query, the rank of the relevant doc before/after BM25 joins the fusion:
                  an average can rise while individual queries get worse; this lists both.
  3. THE DIAL     BM25 weight inside the RRF (0 = semantic only ... large = nearly lexical only), the one knob
                  a team can tune. Runs 5 new searches per query.
  4. console/07_chem_hybrid_flow.console   the same story as Dev Tools requests on real example queries,
                  with the expected rank of the relevant doc written next to every step.

Numbers come from 60 + 60 queries on a 4k-doc subset: differences of a point or two are noise (ANN search, small n).
  python 46_chem_hybrid_flow.py [--reranker .jina-reranker-v3] [--weights 0,0.5,1,2,4,8,16]
"""
import json, math, pathlib, sys, concurrent.futures as cf
from collections import defaultdict
from common import call
from chem_sets import DATA

IX = "chem-multi"
arg = lambda n, d=None: sys.argv[sys.argv.index(n) + 1] if n in sys.argv else d
RERANKER = arg("--reranker", ".jina-reranker-v3")
WEIGHTS = [float(w) for w in arg("--weights", "0,0.5,1,2,4,8,16").split(",")]
W = 50
SEM = ["text_jina", "text_scibert", "text_chemberta"]

saved = json.loads((DATA / "multi/results.json").read_text())
results, ranked = saved["results"], saved["ranked"]
queries = [json.loads(l) for l in open(DATA / "multi/queries.jsonl")]
qrels = defaultdict(dict)
for r in map(json.loads, open(DATA / "multi/qrels.jsonl")):
    qrels[r["query"]][r["doc"]] = r["grade"]
kinds = sorted({q["kind"] for q in queries})
out = []
P = lambda s="": (print(s), out.append(s))


# ---------- helpers ----------
def rank_of(q, name):
    """1-based rank of the best-ranked relevant doc, None if outside the top W."""
    rel = qrels[q["_id"]]
    return next((i + 1 for i, d in enumerate(ranked[name][q["_id"]]) if d in rel), None)

def ndcg_mrr(ids, rel):
    dcg = sum(rel.get(d, 0) / math.log2(i + 2) for i, d in enumerate(ids[:10]))
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(sorted(rel.values(), reverse=True)[:10]))
    return dcg / idcg if idcg else 0.0, next((1 / (i + 1) for i, d in enumerate(ids[:10]) if d in rel), 0.0)

bm25 = lambda q: {"standard": {"query": {"match": {"content": q}}}}
sem = lambda f, q: {"standard": {"query": {"semantic": {"field": f, "query": q}}}}
def weighted(q, wb):
    rs = [{"retriever": sem(f, q), "weight": 1.0} for f in SEM]
    if wb > 0: rs.insert(0, {"retriever": bm25(q), "weight": wb})
    return {"rrf": {"retrievers": rs, "rank_window_size": 100}}


# ---------- 1. the ladder ----------
LADDER = [("bm25", "lexical only"), ("jina", "semantic: Jina"), ("scibert", "semantic: SciBERT"),
          ("chemberta", "semantic: ChemBERTa"), ("jina+bm25", "Jina + BM25 (classic two-way hybrid)"),
          ("rrf3", "RRF of the 3 semantic models"),
          ("rrf4", "+ BM25 joins the fusion (hybrid)"), ("rrf3+rerank", "semantic RRF + reranker"),
          ("rrf4+rerank", "hybrid RRF + reranker")]
P("# Hybrid search ladder: adding lexical search to semantic search")
P("")
for kind in kinds + ["all"]:
    P(f"## {kind} ({results[kind]['n']} queries)")
    P("")
    P("| step | nDCG@10 | MRR@10 | Recall@50 |")
    P("|---|---|---|---|")
    for name, label in LADDER:
        m = results[kind][name]; P(f"| {label} | {m['ndcg@10']:.3f} | {m['mrr@10']:.3f} | {m['recall@50']:.3f} |")
    for a, b, what in (("jina", "jina+bm25", "adding BM25 to Jina alone"),
                       ("rrf3", "rrf4", "adding BM25 to the semantic fusion"),
                       ("rrf3+rerank", "rrf4+rerank", "adding BM25 under the reranker")):
        d = {k: results[kind][b][k] - results[kind][a][k] for k in ("ndcg@10", "mrr@10", "recall@50")}
        P(f"\n*Effect of {what}:* nDCG@10 {d['ndcg@10']:+.3f}, MRR@10 {d['mrr@10']:+.3f}, Recall@50 {d['recall@50']:+.3f}")
    P("")

# ---------- 2. who BM25 helps and hurts ----------
P("## Who BM25 helps and hurts (rank of the relevant doc: semantic fusion -> hybrid; '>50' = not retrieved)")
examples = {}
effects = {}
for kind in kinds:
    rows = []
    for q in (q for q in queries if q["kind"] == kind):
        a, b = rank_of(q, "rrf3"), rank_of(q, "rrf4")
        rows.append((q, a, b, (a or 99) - (b or 99)))        # positive = BM25 moved the doc up
    up, down, same = (sum(r[3] > 0 for r in rows), sum(r[3] < 0 for r in rows), sum(r[3] == 0 for r in rows))
    P(f"\n### {kind}: better for {up}, worse for {down}, unchanged for {same} of {len(rows)} queries")
    effects[kind] = {"n": len(rows), "better": up, "worse": down, "unchanged": same, "gains": [], "losses": []}
    for label, keep, key in (("Biggest gains", lambda r: r[3] > 0, lambda r: -r[3]),
                             ("Biggest losses", lambda r: r[3] < 0, lambda r: r[3])):
        pick = sorted((r for r in rows if keep(r)), key=key)[:3]      # only real gains / real losses
        P(f"\n{label}:" + ("" if pick else " none"))
        for q, a, b, _ in pick:
            P(f"- {a or '>50'} -> {b or '>50'}  `{q['text'][:110]}`")
            effects[kind]["gains" if label == "Biggest gains" else "losses"].append(
                {"query_id": q["_id"], "text": q["text"], "rank_semantic": a, "rank_hybrid": b})
        examples[(kind, label)] = pick[0] if pick else None

# ---------- 3. the dial ----------
P("\n## The dial: BM25 weight inside the RRF (3 semantic retrievers fixed at weight 1)")
sweep = defaultdict(lambda: defaultdict(list))
jobs = [(q, wb) for q in queries for wb in WEIGHTS]
def run(job):
    q, wb = job
    body = {"retriever": weighted(q["text"], wb), "size": 10, "_source": False}
    ids = [h["_id"] for h in call("POST", f"/{IX}/_search", body, timeout=600)["hits"]["hits"]]
    return ndcg_mrr(ids, qrels[q["_id"]])
with cf.ThreadPoolExecutor(6) as ex:
    for (q, wb), (n, m) in zip(jobs, ex.map(run, jobs)):
        sweep[(q["kind"], wb)]["ndcg"].append(n); sweep[(q["kind"], wb)]["mrr"].append(m)
P("")
P("| BM25 weight | " + " | ".join(f"{k} nDCG@10 / MRR@10" for k in kinds) + " |")
P("|---|" + "---|" * len(kinds))
for wb in WEIGHTS:
    cells = [f"{sum(sweep[(k, wb)]['ndcg']) / len(sweep[(k, wb)]['ndcg']):.3f} / "
             f"{sum(sweep[(k, wb)]['mrr']) / len(sweep[(k, wb)]['mrr']):.3f}" for k in kinds]
    P(f"| {wb:g}{' (= no lexical)' if wb == 0 else ''} | " + " | ".join(cells) + " |")

(DATA / "multi/hybrid_report.md").write_text("\n".join(out) + "\n")
(DATA / "multi/hybrid_analysis.json").write_text(json.dumps({
    "effects": effects, "reranker": RERANKER,
    "sweep": {k: {f"{wb:g}": {"ndcg@10": sum(sweep[(k, wb)]["ndcg"]) / len(sweep[(k, wb)]["ndcg"]),
                             "mrr@10": sum(sweep[(k, wb)]["mrr"]) / len(sweep[(k, wb)]["mrr"])} for wb in WEIGHTS} for k in kinds},
}, indent=1))

# ---------- 4. the console walkthrough, on real queries ----------
def pick_example(kind):
    gain, loss = examples.get((kind, "Biggest gains")), examples.get((kind, "Biggest losses"))
    return gain, loss

def steps(q, relevant):
    text = json.dumps(q["text"], ensure_ascii=False)
    def r(name):
        k = rank_of(q, name); return f"rank {k}" if k else "not in top 50"
    sem_r = lambda f: {"standard": {"query": {"semantic": {"field": f, "query": q["text"]}}}}
    bm_r = {"standard": {"query": {"match": {"content": q["text"]}}}}
    def rrf_json(rs): return {"rrf": {"retrievers": rs, "rank_window_size": 100}}
    def rerank_json(inner): return {"text_similarity_reranker": {"retriever": inner, "field": "content",
            "inference_id": RERANKER, "inference_text": q["text"], "rank_window_size": W}}
    body = lambda ret, size=10: f'GET {IX}/_search\n' + json.dumps({"size": size, "_source": ["doc_id", "source"], "retriever": ret}, ensure_ascii=False, indent=2)
    live = call("POST", f"/{IX}/_search", {"retriever": weighted(q["text"], 2.0), "size": W, "_source": False})["hits"]["hits"]
    k2 = next((i + 1 for i, h in enumerate(live) if h["_id"] in qrels[q["_id"]]), None)
    w2 = f"rank {k2}" if k2 else "not in top 50"
    sem3 = [sem_r(f) for f in SEM]
    wlist = [{"retriever": bm_r, "weight": 2.0}] + [{"retriever": s, "weight": 1.0} for s in sem3]
    return [
        ("A. Lexical only (BM25): exact tokens, no meaning", body(bm_r), r("bm25")),
        ("B. Semantic only: Jina v5 (general-purpose)", body(sem_r("text_jina")), r("jina")),
        ("C. Semantic only: SciBERT (scientific prose) on the GCP VM", body(sem_r("text_scibert")), r("scibert")),
        ("D. Semantic only: ChemBERTa (SMILES / chemistry strings) on the GCP VM", body(sem_r("text_chemberta")), r("chemberta")),
        ("E. Fuse the three semantic models with RRF", body(rrf_json(sem3)), r("rrf3")),
        ("F. HYBRID: add BM25 to the fusion. One extra retriever; nothing is re-indexed", body(rrf_json([bm_r] + sem3)), r("rrf4")),
        ("G. Turn the dial: weight BM25 x2 inside the RRF (try 0.5, 1, 4 and watch the rank move)", body({"rrf": {"retrievers": wlist, "rank_window_size": 100}}), w2),
        ("H. Rerank the hybrid candidates with a cross-encoder (top 50)", body(rerank_json(rrf_json([bm_r] + sem3))), r("rrf4+rerank")),
    ]

lines = ["# ===== HYBRID SEARCH: ADDING LEXICAL TO SEMANTIC (chemistry / materials, formula-heavy queries) =====",
         "# Prerequisites once: 43_chem_multi_prepare.py, 44_chem_multi_index.py (index chem-multi), 45_chem_multi_eval.py, 46_chem_hybrid_flow.py",
         "# Each step changes one thing. 'Expected' is where the one relevant document ranked when this file was generated",
         "# (ANN search moves scores in the third decimal; a rank can shift by one).", ""]
for kind in kinds:
    gain, loss = pick_example(kind)
    for tag, ex in (("BM25 HELPS THE 3-MODEL FUSION", gain), ("BM25 HURTS THE 3-MODEL FUSION", loss)):
        if not ex: continue
        q = ex[0]
        relevant = ", ".join(qrels[q["_id"]])
        lines += [f"# ---------- {kind}: a query where {tag} ----------", f"# Query: {q['text']}",
                  f"# Relevant doc(s): {relevant}", ""]
        for title, req, exp in steps(q, relevant):
            lines += [f"# {title}", f"# Expected: {exp}", req, ""]
(pathlib.Path(__file__).parent / "console/07_chem_hybrid_flow.console").write_text("\n".join(lines))
print("\nwrote data/chem/multi/hybrid_report.md and console/07_chem_hybrid_flow.console")
