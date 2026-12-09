"""SciBERT step 2: index the abstracts three ways so the self-hosted model can be compared
against the two EIS-hosted models on the same text.

  abstract_scibert -> scibert-gcp                        (your VM, domain-pretrained BERT)
  abstract_jina    -> .jina-embeddings-v5-text-small     (EIS, general-purpose sentence model)
  abstract_elser   -> .elser-2-elastic                   (EIS, sparse)

Run after 27_scibert_generate.py and 26_register_scibert_endpoint.py. --recreate to start clean.
"""
import json, os, pathlib, sys
from common import call

IX = "papers-scibert"
SCIBERT_ID = os.environ.get("SCIBERT_ENDPOINT_ID", "scibert-gcp")
D = json.loads((pathlib.Path(__file__).parent / "data" / "papers.json").read_text())

if "--recreate" in sys.argv:
    try:
        call("DELETE", f"/{IX}")
        print("dropped", IX)
    except SystemExit:
        pass

MAPPING = {"mappings": {"properties": {
    "paper_id": {"type": "keyword"}, "field": {"type": "keyword"}, "topic": {"type": "keyword"},
    "venue": {"type": "keyword"}, "year": {"type": "integer"}, "keywords": {"type": "keyword"},
    "title": {"type": "text"},
    # one source field, copied into three independent semantic fields
    "abstract": {"type": "text", "copy_to": ["abstract_scibert", "abstract_jina", "abstract_elser"]},
    "abstract_scibert": {"type": "semantic_text", "inference_id": SCIBERT_ID},
    "abstract_jina": {"type": "semantic_text", "inference_id": ".jina-embeddings-v5-text-small"},
    "abstract_elser": {"type": "semantic_text", "inference_id": ".elser-2-elastic"},
}}}

try:
    call("PUT", f"/{IX}", MAPPING)
    print("created", IX)
except SystemExit as e:
    print("exists?", str(e)[:140])

papers = D["papers"]
lines = []
for p in papers:
    lines += [json.dumps({"index": {"_id": p["paper_id"]}}),
              json.dumps({k: p[k] for k in ("paper_id", "field", "topic", "title", "abstract", "keywords", "venue", "year")},
                         ensure_ascii=False)]

# 10 docs per bulk: each one fans out to three inference calls, one of them to a single CPU VM.
STEP = 20
for i in range(0, len(lines), STEP):
    r = call("POST", f"/{IX}/_bulk?refresh=true", "\n".join(lines[i:i + STEP]) + "\n", ndjson=True, timeout=600)
    if r["errors"]:
        bad = [x for x in r["items"] if "error" in list(x.values())[0]][:2]
        print("bulk errors:", json.dumps(bad)[:600])
        sys.exit(1)
    print(f"  indexed {min(i + STEP, len(lines)) // 2}/{len(papers)}", flush=True)

print("docs:", call("GET", f"/{IX}/_count")["count"])
