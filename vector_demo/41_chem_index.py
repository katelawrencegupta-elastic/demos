"""Chemistry/materials corpus, stage 1 step 2: index the judged sets into one Elastic index, `chem-corpus`.

  content          BM25 text (title + body); sub-field content.formula keeps formulas case-sensitive and
                   folds subscripts/superscripts (H₂O -> H2O, 10⁻⁵ -> 10-5) so exact formula tokens match
  text_jina        semantic_text -> .jina-embeddings-v5-text-small (EIS), copied from content
  formula_calc     keyword, computed with RDKit from SMILES (coconut only): the 'enriched' formula retriever

Resumable: ids already in the index are skipped, so a re-run only pays for what is missing.
  python 41_chem_index.py                  # everything
  python 41_chem_index.py --limit 200      # smoke test: first 200 docs per set
  python 41_chem_index.py --only chemrxiv  # one set
  python 41_chem_index.py --recreate       # drop and rebuild (re-embeds everything)
"""
import json, sys, time, concurrent.futures as cf
from rdkit import Chem, RDLogger
from rdkit.Chem.rdMolDescriptors import CalcMolFormula
from common import call
from chem_sets import SETS, DATA, IX

RDLogger.DisableLog("rdApp.*")
arg = lambda name, default=None: sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default
LIMIT, ONLY = int(arg("--limit", 0)), arg("--only")
BATCH, WORKERS = int(arg("--batch", 100)), int(arg("--workers", 6))

SUB = {c: str(i) for i, c in enumerate("₀₁₂₃₄₅₆₇₈₉")}
SUP = {c: str(i) for i, c in enumerate("⁰¹²³⁴⁵⁶⁷⁸⁹")} | {"⁻": "-", "⁺": "+"}
MAPPING = {"mappings": {"properties": {
    "doc_id": {"type": "keyword"}, "source": {"type": "keyword"}, "domain": {"type": "keyword"},
    "title": {"type": "text"},
    "content": {"type": "text", "copy_to": "text_jina",
                "fields": {"formula": {"type": "text", "analyzer": "chem_formula"}}},
    # `flat` = exact vector search; the default ANN index lost ~4% of ChemRxiv and ~18% of Coconut Jina hits (see RUNBOOK)
    "text_jina": {"type": "semantic_text", "inference_id": ".jina-embeddings-v5-text-small",
                  "index_options": {"dense_vector": {"type": "flat"}}},
    "formula_calc": {"type": "keyword"},
}}, "settings": {"analysis": {
    "char_filter": {"sub_sup": {"type": "mapping",
        "mappings": [f"{k}=>{v}" for k, v in (SUB | SUP).items()] + ["×=>x", "·=>."]}},
    "tokenizer": {"chem_tok": {"type": "char_group", "tokenize_on_chars": ["whitespace", ",", ";", "\""]}},
    "filter": {"trim_punct": {"type": "pattern_replace", "pattern": "^[(\\[]+|[.)\\]:]+$", "replacement": ""}},
    "analyzer": {"chem_formula": {"type": "custom", "char_filter": ["sub_sup"], "tokenizer": "chem_tok",
                                  "filter": ["trim_punct"]}},
}}}

def create_index():
    if "--recreate" in sys.argv:
        try: call("DELETE", f"/{IX}"); print("dropped", IX)
        except SystemExit: pass
    try: call("PUT", f"/{IX}", MAPPING); print("created", IX)
    except SystemExit as e: print("index exists, resuming:", str(e)[:80])

def existing_ids(source):
    """All doc ids already indexed for one source, via PIT + search_after."""
    pit = call("POST", f"/{IX}/_pit?keep_alive=2m")["id"]
    ids, after = set(), None
    try:
        while True:
            body = {"size": 5000, "_source": False, "pit": {"id": pit, "keep_alive": "2m"},
                    "query": {"term": {"source": source}}, "sort": [{"_shard_doc": "asc"}]}
            if after: body["search_after"] = after
            hits = call("POST", "/_search", body)["hits"]["hits"]
            if not hits: break
            ids.update(h["_id"] for h in hits); after = hits[-1]["sort"]
    finally:
        call("DELETE", "/_pit", {"id": pit})
    return ids

def smiles_formula(s):
    try:
        m = Chem.MolFromSmiles(s)
        return CalcMolFormula(m) if m else None
    except Exception:
        return None

def to_action(key, domain, d):
    _id = f"{key}:{d['_id']}"
    content = (d["title"] + "\n" + d["text"]).strip() if d["title"] else d["text"]
    doc = {"doc_id": d["_id"], "source": key, "domain": domain, "title": d["title"], "content": content}
    if key == "coconut":
        doc["formula_calc"] = smiles_formula(d["text"])
    return json.dumps({"index": {"_id": _id}}) + "\n" + json.dumps(doc, ensure_ascii=False) + "\n"

def send(lines):
    for attempt in range(3):
        r = call("POST", f"/{IX}/_bulk", "".join(lines), ndjson=True, timeout=900)
        if not r["errors"]: return len(lines)
        bad = [i for i in r["items"] if "error" in list(i.values())[0]]
        if attempt == 2: raise SystemExit("bulk errors: " + json.dumps(bad[:2])[:600])
        time.sleep(5)

create_index()
total_t = time.time()
for key, (repo, _splits, domain, _lic) in SETS.items():
    if ONLY and key != ONLY: continue
    docs = [json.loads(l) for l in open(DATA / key / "corpus.jsonl")]
    if LIMIT: docs = docs[:LIMIT]
    have = existing_ids(key)
    todo = [d for d in docs if f"{key}:{d['_id']}" not in have]
    print(f"{key}: {len(docs)} docs, {len(have)} already indexed, {len(todo)} to do", flush=True)
    t0, done = time.time(), 0
    batches = [[to_action(key, domain, d) for d in todo[i:i + BATCH]] for i in range(0, len(todo), BATCH)]
    with cf.ThreadPoolExecutor(WORKERS) as ex:
        for n in ex.map(send, batches):
            done += n
            if done % (BATCH * 20) == 0 or done == len(todo):
                print(f"  {done}/{len(todo)}  {done / (time.time() - t0):.0f} docs/s", flush=True)
call("POST", f"/{IX}/_refresh")
print("total docs:", call("GET", f"/{IX}/_count")["count"], f"({time.time() - total_t:.0f}s)")
