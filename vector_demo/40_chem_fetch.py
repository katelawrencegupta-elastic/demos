"""Chemistry/materials corpus, stage 1 step 1: download the judged retrieval sets (BEIR layout) to data/chem/.

Each set becomes  data/chem/<key>/{corpus,queries,qrels}.jsonl . ~0.3 GB total. Re-runnable (skips finished sets).
The ChemTEB sets (BASF-AI) are CC BY-NC: fine for internal relevancy testing, not for redistribution.
"""
import json, sys, time, urllib.request, urllib.error, io
import pyarrow.parquet as pq
from chem_sets import SETS, DATA

def get(url):
    for attempt in range(6):          # the HF CDN resets connections now and then
        try:
            with urllib.request.urlopen(url, timeout=300) as r:
                return r.read()
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if attempt == 5:
                raise
            time.sleep(3 * (attempt + 1))

def table(urls):
    return [row for u in urls for row in pq.read_table(io.BytesIO(get(u))).to_pylist()]

def dump(path, rows):
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

for key, (repo, splits, *_rest) in SETS.items():
    out = DATA / key
    if (out / "qrels.jsonl").exists() and "--force" not in sys.argv:
        print(f"{key}: have it"); continue
    out.mkdir(parents=True, exist_ok=True)
    conv = json.loads(get(f"https://huggingface.co/api/datasets/{repo}/parquet"))
    corpus = [r for urls in conv["corpus"].values() for r in table(urls)]
    queries = [r for urls in conv["queries"].values() for r in table(urls)]
    qrels = [r for s, urls in conv["default"].items() if s in splits for r in table(urls)]
    qrels = [r for r in qrels if r["score"] > 0]
    dump(out / "corpus.jsonl", [{"_id": str(r["_id"]), "title": r.get("title") or "", "text": r["text"]} for r in corpus])
    dump(out / "queries.jsonl", [{"_id": str(r["_id"]), "text": r["text"]} for r in queries])
    dump(out / "qrels.jsonl", [{"query": str(r["query-id"]), "doc": str(r["corpus-id"]), "grade": int(r["score"])} for r in qrels])
    print(f"{key}: {len(corpus)} docs, {len(queries)} queries, {len(qrels)} judgments")
