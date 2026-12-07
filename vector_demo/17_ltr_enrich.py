"""LTR step 1: add order-derived behaviour signals to products-jina (units_sold, return_rate).
These are the 'behavioural' features a ranking model can use on top of text relevance.
Source: data/orders.json (synthetic, from 14_generate_orders.py). Safe to re-run."""
import json, pathlib, collections
from common import call
IX = "products-jina"
orders = json.loads((pathlib.Path(__file__).parent / "data" / "orders.json").read_text())
units, returned = collections.Counter(), collections.Counter()
for o in orders:
    if o["status"] == "cancelled": continue          # cancelled orders are not demand
    units[o["sku"]] += o["quantity"]
    if o["status"] == "returned": returned[o["sku"]] += o["quantity"]
call("PUT", f"/{IX}/_mapping", {"properties": {"units_sold": {"type": "integer"}, "return_rate": {"type": "float"}}})
ids = {}
r = call("POST", f"/{IX}/_search", {"size": 2000, "_source": ["sku"], "query": {"match_all": {}}})
for h in r["hits"]["hits"]: ids[h["_source"]["sku"]] = h["_id"]
lines = []
for sku, _id in ids.items():
    u = units.get(sku, 0)
    lines.append(json.dumps({"update": {"_id": _id}}))
    lines.append(json.dumps({"doc": {"units_sold": u, "return_rate": round(returned.get(sku, 0) / u, 4) if u else 0.0}}))
res = call("POST", f"/{IX}/_bulk?refresh=true", "\n".join(lines) + "\n", ndjson=True)
print("products:", len(ids), "updated, errors:", res["errors"], "| with orders:", sum(1 for s in ids if units.get(s)))
