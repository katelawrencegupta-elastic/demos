"""ChemBERTa step 1: build a molecule corpus with authoritative structures from PubChem.

ChemBERTa is a RoBERTa trained on SMILES strings, not prose -- it embeds chemical structure
notation. So its corpus is molecules, not the abstracts the SciBERT segment uses.

SMILES are fetched from PubChem rather than written by an LLM: a hallucinated SMILES often
still parses, so it would be silently wrong. Every structure is then re-parsed and canonicalised
with RDKit, and the formula RDKit computes is compared against the formula PubChem reported.
Rows that disagree are dropped.

Needs the venv:  .venv/bin/pip install rdkit
Writes data/molecules.json.
"""
import json, pathlib, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    from rdkit import Chem, RDLogger
    from rdkit.Chem import Descriptors, rdMolDescriptors
    RDLogger.DisableLog("rdApp.*")
except ImportError:
    sys.exit("rdkit missing -- run: .venv/bin/pip install rdkit, then .venv/bin/python 30_molecules_fetch.py")

OUT = pathlib.Path(__file__).parent / "data" / "molecules.json"
PUG = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/name/{}/property/SMILES,ConnectivitySMILES,MolecularFormula,MolecularWeight,IUPACName/JSON"

CLASSES = {
    "nsaid": ["aspirin", "ibuprofen", "naproxen", "diclofenac", "ketoprofen", "indomethacin", "celecoxib", "piroxicam"],
    "opioid": ["morphine", "codeine", "oxycodone", "hydrocodone", "fentanyl", "tramadol", "naloxone"],
    "beta_blocker": ["propranolol", "atenolol", "metoprolol", "bisoprolol", "carvedilol", "nadolol"],
    "statin": ["atorvastatin", "simvastatin", "pravastatin", "rosuvastatin", "lovastatin", "fluvastatin"],
    "ssri": ["fluoxetine", "sertraline", "paroxetine", "citalopram", "escitalopram", "fluvoxamine"],
    "benzodiazepine": ["diazepam", "lorazepam", "alprazolam", "clonazepam", "midazolam", "temazepam"],
    "beta_lactam": ["penicillin G", "amoxicillin", "ampicillin", "cephalexin", "ceftriaxone", "meropenem"],
    "antibiotic_other": ["tetracycline", "doxycycline", "ciprofloxacin", "levofloxacin", "azithromycin", "erythromycin"],
    "stimulant": ["caffeine", "nicotine", "amphetamine", "methylphenidate", "theophylline", "theobromine"],
    "vitamin": ["ascorbic acid", "retinol", "cholecalciferol", "thiamine", "riboflavin", "niacin", "folic acid", "biotin"],
    "sugar": ["glucose", "fructose", "sucrose", "lactose", "galactose", "ribose", "maltose"],
    "amino_acid": ["glycine", "alanine", "valine", "leucine", "phenylalanine", "tryptophan", "tyrosine", "serine"],
    "solvent": ["ethanol", "methanol", "acetone", "benzene", "toluene", "chloroform", "hexane", "dichloromethane"],
    "antidiabetic": ["metformin", "glipizide", "glyburide", "pioglitazone", "sitagliptin"],
}


def fetch(job):
    klass, name = job
    url = PUG.format(urllib.parse.quote(name))
    for attempt in range(3):
        try:
            # PubChem asks for <=5 requests/second; the pool is small and this sleep keeps us under.
            time.sleep(0.3)
            req = urllib.request.Request(url, headers={"User-Agent": "elastic-vector-demo/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                props = json.loads(r.read())["PropertyTable"]["Properties"][0]
        except Exception as e:                      # noqa: BLE001 - transient PubChem errors
            if attempt == 2:
                print(f"  !! {name}: {type(e).__name__}")
                return None
            time.sleep(1.5 * (attempt + 1))
            continue

        smiles = props.get("SMILES") or props.get("ConnectivitySMILES")
        if not smiles:
            print(f"  !! {name}: no SMILES in PubChem response")
            return None

        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            print(f"  !! {name}: RDKit could not parse {smiles!r}")
            return None
        rd_formula = rdMolDescriptors.CalcMolFormula(mol).replace("+", "").replace("-", "")
        pc_formula = str(props.get("MolecularFormula", "")).replace("+", "").replace("-", "")
        if pc_formula and rd_formula != pc_formula:
            print(f"  !! {name}: formula mismatch RDKit={rd_formula} PubChem={pc_formula} -- dropped")
            return None

        return {
            "name": name, "klass": klass, "cid": props.get("CID"),
            "smiles": Chem.MolToSmiles(mol),            # RDKit canonical form
            "pubchem_smiles": smiles,
            "iupac_name": props.get("IUPACName", ""),
            "formula": rd_formula,
            "mw": round(Descriptors.MolWt(mol), 2),
            "logp": round(Descriptors.MolLogP(mol), 2),
            "tpsa": round(Descriptors.TPSA(mol), 2),
            "heavy_atoms": mol.GetNumHeavyAtoms(),
            "rings": rdMolDescriptors.CalcNumRings(mol),
        }
    return None


if __name__ == "__main__":
    jobs = [(k, n) for k, names in CLASSES.items() for n in names]
    print(f"fetching {len(jobs)} molecules from PubChem ...")
    with ThreadPoolExecutor(3) as ex:
        res = list(ex.map(fetch, jobs))
    good = [r for r in res if r]
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({"source": "PubChem PUG REST", "validated_with": "RDKit",
                               "classes": list(CLASSES), "molecules": good}, indent=1))
    print(f"\nkept {len(good)} of {len(jobs)} -> {OUT.name}")
    from collections import Counter
    print(dict(Counter(m["klass"] for m in good)))
