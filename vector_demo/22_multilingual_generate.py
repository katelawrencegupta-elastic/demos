"""Multilingual step 1: generate localized product copy and known-item shopper queries with an EIS-hosted LLM.

For 120 catalog products (10 per department, seeded sample) the LLM writes, in English + es/fr/de/ja:
  name, a ~70-word summary, and one shopper query that the product answers WITHOUT using its name or brand.
The query's target is that product, so retrieval can be scored as known-item search.
Writes data/multilingual.json. NOTE: the translations and queries are machine-generated and not reviewed by native speakers.
"""
import json, random, re, pathlib
from concurrent.futures import ThreadPoolExecutor
from common import call

LLM = ".anthropic-claude-5.5-haiku-completion"
LANGS = {"en": "English", "es": "Spanish", "fr": "French", "de": "German", "ja": "Japanese"}
PER_DEPT, SEED = 10, 21
OUT = pathlib.Path(__file__).parent / "data" / "multilingual.json"

def sample():
    r = call("POST", "/products-jina/_search", {"size": 2000, "_source": ["sku", "name", "brand", "category", "subcategory", "description"], "query": {"match_all": {}}})
    by = {}
    for h in r["hits"]["hits"]: by.setdefault(h["_source"]["category"], []).append(h["_source"])
    rng = random.Random(SEED); out = []
    for cat in sorted(by):
        items = sorted(by[cat], key=lambda x: x["sku"]); rng.shuffle(items); out += items[:PER_DEPT]
    return out

PROMPT = """You are localizing an ecommerce catalog. Product (English):
name: {name}
brand: {brand}
category: {category} / {subcategory}
description: {description}

Return ONLY one JSON object with keys en, es, fr, de, ja. Each value is an object with:
  "name": the product name in that language (keep the brand name unchanged; translate descriptive words),
  "summary": a fluent, natural ~70-word product summary in that language, faithful to the description,
  "query": ONE short shopper search query (4-12 words) in that language describing the need this product meets.
            It must NOT contain the brand or the product's name, and should be phrased like a real shopper, not a translation of the product title.
Write each language natively (the en entry is English). No markdown, no commentary."""

def gen(p, tries=3):
    for _ in range(tries):
        try:
            r = call("POST", f"/_inference/completion/{LLM}", {"input": PROMPT.format(**p)}, timeout=600)
            m = re.search(r"\{.*\}", r["completion"][0]["result"], re.S); d = json.loads(m.group(0))
            ok = all(l in d and all(d[l].get(k) for k in ("name", "summary", "query")) for l in LANGS)
            leak = any(p["brand"].lower() in d[l]["query"].lower() for l in LANGS)   # query must not name the brand
            if ok and not leak: return {"sku": p["sku"], "category": p["category"], "subcategory": p.get("subcategory"), "brand": p["brand"], "english_name": p["name"], "i18n": {l: d[l] for l in LANGS}}
        except (SystemExit, Exception): pass
    return None

if __name__ == "__main__":
    prods = sample(); print("sampled", len(prods))
    with ThreadPoolExecutor(8) as ex: res = list(ex.map(gen, prods))
    good = [r for r in res if r]
    OUT.write_text(json.dumps({"llm": LLM, "languages": LANGS, "seed": SEED, "products": good}, ensure_ascii=False, indent=1))
    print("generated", len(good), "of", len(prods), "->", OUT.name)
