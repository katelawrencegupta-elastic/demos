"""ChemBERTa step 3: does the self-hosted learned embedding recover classical structural similarity?

For every molecule, its own SMILES is the query (the molecule itself is excluded from results):
  - ChemBERTa  : top-10 from Elasticsearch, embedded by the model on the GCP VM
  - Morgan/Tanimoto : top-10 computed locally by RDKit (radius 2, 2048 bits) -- the cheminformatics
                      baseline that needs no model, no GPU and no VM at all
Reports same-class precision@5 for each, and how much the two top-10 lists overlap.

Needs the venv:  .venv/bin/python 32_capture_chemberta.py
Writes data/chemberta_results.json.
"""
import json, os, pathlib, statistics, sys, time
from common import call

try:
    from rdkit import Chem, DataStructs, RDLogger
    from rdkit.Chem import rdFingerprintGenerator
    RDLogger.DisableLog("rdApp.*")
except ImportError:
    sys.exit("rdkit missing -- run: .venv/bin/python 32_capture_chemberta.py")

IX = "molecules-chemberta"
CHEM_ID = os.environ.get("CHEMBERTA_ENDPOINT_ID", "chemberta-gcp")
HERE = pathlib.Path(__file__).parent
D = json.loads((HERE / "data" / "molecules.json").read_text())
OUT = HERE / "data" / "chemberta_results.json"
K, P = 10, 5

MOLS = D["molecules"]
BY_NAME = {m["name"]: m for m in MOLS}
gen = rdFingerprintGenerator.GetMorganGenerator(radius=2, fpSize=2048)
FPS = {m["name"]: gen.GetFingerprint(Chem.MolFromSmiles(m["smiles"])) for m in MOLS}


def morgan_neighbours(name):
    fp, out = FPS[name], []
    for other in MOLS:
        if other["name"] == name:
            continue
        out.append((DataStructs.TanimotoSimilarity(fp, FPS[other["name"]]), other["name"]))
    out.sort(reverse=True)
    return [n for _, n in out[:K]]


def chemberta_neighbours(m):
    body = {"size": K + 1, "_source": ["name", "klass"],
            "query": {"semantic": {"field": "smiles_chemberta", "query": m["smiles"]}}}
    t0 = time.time()
    r = call("POST", f"/{IX}/_search", body, timeout=300)
    lat = (time.time() - t0) * 1000
    names = [h["_source"]["name"] for h in r["hits"]["hits"] if h["_source"]["name"] != m["name"]]
    return names[:K], lat


def precision_at(names, klass, p=P):
    top = names[:p]
    return sum(1 for n in top if BY_NAME[n]["klass"] == klass) / max(len(top), 1)


if __name__ == "__main__":
    print(f"{IX}: {call('GET', f'/{IX}/_count')['count']} molecules, {len(MOLS)} queries\n")
    cb_p, mg_p, overlaps, lats = [], [], [], []
    per_class = {}

    for m in MOLS:
        cb, lat = chemberta_neighbours(m)
        mg = morgan_neighbours(m["name"])
        lats.append(lat)
        cb_prec, mg_prec = precision_at(cb, m["klass"]), precision_at(mg, m["klass"])
        cb_p.append(cb_prec)
        mg_p.append(mg_prec)
        overlaps.append(len(set(cb) & set(mg)) / K)
        d = per_class.setdefault(m["klass"], {"chemberta": [], "morgan": [], "overlap": []})
        d["chemberta"].append(cb_prec)
        d["morgan"].append(mg_prec)
        d["overlap"].append(len(set(cb) & set(mg)) / K)

    summary = {
        "chemberta_precision@5": round(sum(cb_p) / len(cb_p), 4),
        "morgan_tanimoto_precision@5": round(sum(mg_p) / len(mg_p), 4),
        "top10_overlap": round(sum(overlaps) / len(overlaps), 4),
        "chemberta_median_latency_ms": round(statistics.median(lats), 1),
        "chemberta_p95_latency_ms": round(sorted(lats)[int(len(lats) * 0.95) - 1], 1),
        "queries": len(MOLS),
    }
    by_class = {k: {m: round(sum(v) / len(v), 3) for m, v in d.items()} for k, d in sorted(per_class.items())}

    print(json.dumps(summary, indent=1))
    print("\nsame-class precision@5 by class (chemberta / morgan / list overlap):")
    for k, v in by_class.items():
        print(f"  {k:<18} {v['chemberta']:.3f}  {v['morgan']:.3f}  {v['overlap']:.3f}")

    ep = call("GET", f"/_inference/text_embedding/{CHEM_ID}")
    OUT.write_text(json.dumps({
        "index": IX, "corpus": "PubChem structures, RDKit validated", "k": K, "p": P,
        "endpoint": {"service": ep["endpoints"][0]["service"],
                     "url": ep["endpoints"][0]["service_settings"].get("url")},
        "summary": summary, "by_class": by_class,
    }, indent=1))
    print(f"\nwrote {OUT.name}")
