"""Multilingual step 2: one index, one document per product per language (en/es/fr/de/ja), embedded by a multilingual model at ingest.
Run after 22_multilingual_generate.py. Use --recreate to start clean."""
import json, sys, pathlib
from common import call
IX = "products-multilingual"
D = json.loads((pathlib.Path(__file__).parent / "data" / "multilingual.json").read_text())
if "--recreate" in sys.argv:
    try: call("DELETE", f"/{IX}")
    except SystemExit: pass
try:
    call("PUT", f"/{IX}", {"mappings": {"properties": {
        "sku": {"type": "keyword"}, "language": {"type": "keyword"}, "name": {"type": "text"}, "brand": {"type": "keyword"},
        "category": {"type": "keyword"}, "subcategory": {"type": "keyword"},
        "summary": {"type": "text", "copy_to": "summary_semantic"},
        "summary_semantic": {"type": "semantic_text", "inference_id": ".jina-embeddings-v5-text-small"}}}})
    print("created", IX)
except SystemExit as e: print("exists?", str(e)[:120])
lines = []
for p in D["products"]:
    for lang, t in p["i18n"].items():
        lines += [json.dumps({"index": {"_id": f"{p['sku']}-{lang}"}}),
                  json.dumps({"sku": p["sku"], "language": lang, "name": t["name"], "brand": p["brand"], "category": p["category"], "subcategory": p["subcategory"], "summary": t["summary"]}, ensure_ascii=False)]
for i in range(0, len(lines), 200):          # 100 docs per bulk so the ingest-time embedding calls stay small
    r = call("POST", f"/{IX}/_bulk?refresh=true", "\n".join(lines[i:i + 200]) + "\n", ndjson=True)
    if r["errors"]: print("bulk errors:", [x for x in r["items"] if "error" in list(x.values())[0]][:2]); sys.exit(1)
print("docs:", call("GET", f"/{IX}/_count")["count"])
