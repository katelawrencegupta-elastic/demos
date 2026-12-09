"""SciBERT step 1: generate a small corpus of scientific abstracts + known-item researcher queries.

SciBERT was pretrained on Semantic Scholar full texts (biomedical and computer science heavy),
so the corpus leans that way -- this is the text the model was actually built for, unlike the
retail catalog the rest of the demo uses.

Each paper gets one query that the paper answers WITHOUT reusing its title, so retrieval can be
scored as known-item search, the same way 22_multilingual_generate.py does.
Writes data/papers.json. NOTE: titles, abstracts and queries are machine-generated; they are
plausible-sounding synthetic papers, not real literature. Never present them as real citations.
"""
import json, pathlib, re
from concurrent.futures import ThreadPoolExecutor
from common import call

LLM = ".anthropic-claude-5.5-haiku-completion"
PER_FIELD = 6
OUT = pathlib.Path(__file__).parent / "data" / "papers.json"

FIELDS = {
    "biomedical": ["CRISPR gene editing delivery", "tumour microenvironment immunology", "antibiotic resistance mechanisms",
                   "single-cell RNA sequencing methods", "neurodegeneration protein aggregation", "vaccine adjuvant design"],
    "computer_science": ["transformer attention efficiency", "graph neural network expressivity", "differential privacy in training",
                         "distributed consensus protocols", "program synthesis from examples", "retrieval augmented generation"],
    "materials": ["perovskite solar cell stability", "solid-state battery electrolytes", "two-dimensional material synthesis",
                  "high-entropy alloy mechanics", "metal-organic framework gas capture", "self-healing polymer networks"],
    "chemistry": ["asymmetric organocatalysis", "electrochemical CO2 reduction", "photoredox C-H activation",
                  "protein-ligand binding thermodynamics", "flow chemistry scale-up", "mass spectrometry proteomics"],
}

PROMPT = """You are writing a realistic but FICTIONAL scientific paper record for a search demo corpus.

Field: {field}
Topic: {topic}
Variant: {n} (make this distinct from other papers on the same topic -- different method, organism, material or framing)

Return ONLY one JSON object with these keys:
  "title": a specific paper title, 8-16 words, in the style of a real journal article
  "abstract": a 150-200 word abstract using the real technical vocabulary of this field,
              structured as background, method, result, implication. Include at least one concrete
              quantitative result. Do NOT start with the word "Abstract".
  "keywords": array of 4-6 lowercase technical keywords
  "venue": a plausible journal or conference name for this field
  "year": an integer between 2019 and 2025
  "query": ONE question a researcher would type into a literature search to find THIS paper,
           12-25 words, phrased as a research need. It must NOT reuse the title's distinctive
           wording and must NOT name the venue.

No markdown, no commentary, no code fences."""


def gen(job):
    field, topic, n = job
    for _ in range(3):
        try:
            r = call("POST", f"/_inference/completion/{LLM}",
                     {"input": PROMPT.format(field=field.replace("_", " "), topic=topic, n=n)}, timeout=600)
            m = re.search(r"\{.*\}", r["completion"][0]["result"], re.S)
            d = json.loads(m.group(0))
            if not all(d.get(k) for k in ("title", "abstract", "keywords", "venue", "year", "query")):
                continue
            words = len(d["abstract"].split())
            if not (110 <= words <= 260):
                continue
            # reject a query that just echoes the title
            t = set(re.findall(r"[a-z]{5,}", d["title"].lower()))
            q = set(re.findall(r"[a-z]{5,}", d["query"].lower()))
            if t and len(t & q) / len(t) > 0.6:
                continue
            return {"paper_id": f"{field[:4]}-{topic[:12].replace(' ', '')}-{n}".lower(),
                    "field": field, "topic": topic, "title": d["title"], "abstract": d["abstract"],
                    "keywords": [str(k).lower() for k in d["keywords"]], "venue": d["venue"],
                    "year": int(d["year"]), "query": d["query"]}
        except Exception:                      # noqa: BLE001 - LLM output varies; retry and move on
            pass
    return None


if __name__ == "__main__":
    jobs = [(f, t, n) for f, topics in FIELDS.items() for t in topics for n in range(1, PER_FIELD + 1)]
    print(f"generating {len(jobs)} papers with {LLM} ...")
    with ThreadPoolExecutor(10) as ex:
        res = list(ex.map(gen, jobs))
    good = [r for r in res if r]
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({"llm": LLM, "synthetic": True, "fields": list(FIELDS), "papers": good},
                              ensure_ascii=False, indent=1))
    print(f"kept {len(good)} of {len(jobs)} -> {OUT.name}")
