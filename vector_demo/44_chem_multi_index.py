"""Multi-model experiment, step 2: index the subset from 43_chem_multi_prepare.py into `chem-multi`, embedded three ways.

  text_jina       .jina-embeddings-v5-text-small   (EIS, general-purpose)
  text_scibert    scibert-gcp                      (your GCP VM, scientific prose)
  text_chemberta  chemberta-gcp                    (your GCP VM, SMILES / chemistry strings)

All three are semantic_text fields filled by copy_to from `content`; BM25 runs on `content` too.
The two VM models are the bottleneck (~1.5 and ~3 docs/s, serialised), so the load takes about an hour for ~4k docs.
Resumable (ids already indexed are skipped).  --limit N for a smoke test, --recreate to rebuild, --workers/--batch to tune,
--corpus FILE to add more documents (e.g. data/chem/holdout/corpus_add.jsonl from 49_chem_holdout_prepare.py).
"""
import json, sys, time, concurrent.futures as cf
from rdkit import Chem, RDLogger
from rdkit.Chem.rdMolDescriptors import CalcMolFormula
from common import call
from chem_sets import DATA

IX = "chem-multi"
RDLogger.DisableLog("rdApp.*")
arg = lambda n, d=None: sys.argv[sys.argv.index(n) + 1] if n in sys.argv else d
LIMIT, BATCH, WORKERS = int(arg("--limit", 0)), int(arg("--batch", 16)), int(arg("--workers", 2))
FIELDS = {"text_jina": ".jina-embeddings-v5-text-small", "text_scibert": "scibert-gcp", "text_chemberta": "chemberta-gcp"}
MAPPING = {"mappings": {"properties": {
    "doc_id": {"type": "keyword"}, "source": {"type": "keyword"}, "title": {"type": "text"},
    "content": {"type": "text", "copy_to": list(FIELDS)},
    "formula_calc": {"type": "keyword"},
    # `flat` = exact (brute-force) vector search. For a RELEVANCY study that removes approximate-kNN misses as a confound: the first
    # build of this index used the default ANN settings and silently lost ~25% of Jina hits (see RUNBOOK). Fine at ~4k docs.
    **{f: {"type": "semantic_text", "inference_id": i, "index_options": {"dense_vector": {"type": "flat"}}} for f, i in FIELDS.items()},
}}}

if "--recreate" in sys.argv:
    try: call("DELETE", f"/{IX}"); print("dropped", IX)
    except SystemExit: pass
try: call("PUT", f"/{IX}", MAPPING); print("created", IX)
except SystemExit as e: print("index exists, resuming:", str(e)[:70])

def existing_ids():
    pit = call("POST", f"/{IX}/_pit?keep_alive=2m")["id"]; ids, after = set(), None
    try:
        while True:
            body = {"size": 5000, "_source": False, "pit": {"id": pit, "keep_alive": "2m"}, "sort": [{"_shard_doc": "asc"}]}
            if after: body["search_after"] = after
            hits = call("POST", "/_search", body)["hits"]["hits"]
            if not hits: break
            ids.update(h["_id"] for h in hits); after = hits[-1]["sort"]
    finally:
        call("DELETE", "/_pit", {"id": pit})
    return ids

def formula(s):
    try:
        m = Chem.MolFromSmiles(s); return CalcMolFormula(m) if m else None
    except Exception: return None

def action(d):
    content = (d["title"] + "\n" + d["text"]).strip() if d.get("title") else d["text"]
    doc = {"doc_id": d["_id"], "source": d["source"], "title": d.get("title", ""), "content": content}
    if d["source"] == "coconut": doc["formula_calc"] = formula(d["text"])
    return json.dumps({"index": {"_id": d["_id"]}}) + "\n" + json.dumps(doc, ensure_ascii=False) + "\n"

def send(batch):
    body, n = batch
    for attempt in range(3):
        r = call("POST", f"/{IX}/_bulk", body, ndjson=True, timeout=900)
        if not r["errors"]: return n
        bad = [i for i in r["items"] if "error" in list(i.values())[0]]
        if attempt == 2: raise SystemExit("bulk errors: " + json.dumps(bad[:2])[:600])
        time.sleep(10)

CORPUS = arg("--corpus", str(DATA / "multi/corpus.jsonl"))      # default: the subset from 43_chem_multi_prepare.py
docs = [json.loads(l) for l in open(CORPUS)]
if LIMIT: docs = docs[:LIMIT]
have = existing_ids()
todo = [d for d in docs if d["_id"] not in have]
print(f"{len(docs)} docs, {len(have)} already indexed, {len(todo)} to do", flush=True)
batches = [("".join(action(d) for d in todo[i:i + BATCH]), len(todo[i:i + BATCH])) for i in range(0, len(todo), BATCH)]
t0, done = time.time(), 0
with cf.ThreadPoolExecutor(WORKERS) as ex:
    for n in ex.map(send, batches):
        done += n
        elapsed = time.time() - t0
        print(f"  {done}/{len(todo)}  {done / elapsed:.2f} docs/s  eta {(len(todo) - done) / (done / elapsed) / 60:.0f} min", flush=True)
call("POST", f"/{IX}/_refresh")
print("docs:", call("GET", f"/{IX}/_count")["count"], f"({time.time() - t0:.0f}s)")
