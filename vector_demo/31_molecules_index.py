"""ChemBERTa step 2: index the molecules, embedding each SMILES string with the self-hosted model.

The semantic field holds the SMILES, not the name -- ChemBERTa reads structure notation.
A second semantic field embeds the English name with an EIS model, so the demo can show the
same index answering both a structural query and a plain-language one.

Run after 30_molecules_fetch.py and 26_register_vm_endpoints.py. --recreate to start clean.
"""
import json, os, pathlib, sys
from common import call

IX = "molecules-chemberta"
CHEM_ID = os.environ.get("CHEMBERTA_ENDPOINT_ID", "chemberta-gcp")
D = json.loads((pathlib.Path(__file__).parent / "data" / "molecules.json").read_text())

if "--recreate" in sys.argv:
    try:
        call("DELETE", f"/{IX}")
        print("dropped", IX)
    except SystemExit:
        pass

MAPPING = {"mappings": {"properties": {
    "name": {"type": "text", "fields": {"kw": {"type": "keyword"}}, "copy_to": "name_semantic"},
    "iupac_name": {"type": "text"},
    "klass": {"type": "keyword"}, "formula": {"type": "keyword"}, "cid": {"type": "long"},
    "mw": {"type": "float"}, "logp": {"type": "float"}, "tpsa": {"type": "float"},
    "heavy_atoms": {"type": "integer"}, "rings": {"type": "integer"},
    # structure notation -> the self-hosted ChemBERTa on the GCP VM
    "smiles": {"type": "keyword", "copy_to": "smiles_chemberta"},
    "smiles_chemberta": {"type": "semantic_text", "inference_id": CHEM_ID},
    # the English name -> an EIS model, for the plain-language side of the demo
    "name_semantic": {"type": "semantic_text", "inference_id": ".jina-embeddings-v5-text-small"},
}}}

try:
    call("PUT", f"/{IX}", MAPPING)
    print("created", IX)
except SystemExit as e:
    print("exists?", str(e)[:140])

FIELDS = ("name", "iupac_name", "klass", "formula", "cid", "mw", "logp", "tpsa",
          "heavy_atoms", "rings", "smiles")
lines = []
for m in D["molecules"]:
    lines += [json.dumps({"index": {"_id": m["name"].replace(" ", "_")}}),
              json.dumps({k: m[k] for k in FIELDS}, ensure_ascii=False)]

STEP = 20          # 10 docs per bulk; each fans out to the single CPU VM
for i in range(0, len(lines), STEP):
    r = call("POST", f"/{IX}/_bulk?refresh=true", "\n".join(lines[i:i + STEP]) + "\n", ndjson=True, timeout=600)
    if r["errors"]:
        bad = [x for x in r["items"] if "error" in list(x.values())[0]][:2]
        print("bulk errors:", json.dumps(bad)[:600])
        sys.exit(1)
    print(f"  indexed {min(i + STEP, len(lines)) // 2}/{len(D['molecules'])}", flush=True)

print("docs:", call("GET", f"/{IX}/_count")["count"])
