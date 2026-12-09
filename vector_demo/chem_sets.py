"""Shared definition of the judged retrieval sets used by the chemistry/materials relevancy corpus."""
import pathlib

DATA = pathlib.Path(__file__).parent / "data" / "chem"
IX = "chem-corpus"

# key -> (HF repo, qrels splits to use, domain, license note)
SETS = {
    "chemrxiv":   ("BASF-AI/ChemRxivRetrieval",     ["test"],                "chemistry",    "cc-by-nc-4.0"),
    "chemnq":     ("BASF-AI/ChemNQRetrieval",       ["test"],                "chemistry",    "cc-by-nc-sa-4.0"),
    "chemhotpot": ("BASF-AI/ChemHotpotQARetrieval", ["train", "dev", "test"], "chemistry",   "cc-by-nc-sa-4.0"),
    "coconut":    ("BASF-AI/SmallCoconutRetrieval", ["test"],                "natural-product SMILES/formula", "see dataset card"),
    "scifact":    ("mteb/scifact",                  ["test"],                "control: biomed claims", "unknown"),
    "nfcorpus":   ("mteb/nfcorpus",                 ["test"],                "control: nutrition/medical", "see dataset card"),
}
