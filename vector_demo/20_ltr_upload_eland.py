"""LTR step 4 (ECH / self-managed only): upload the trained XGBoost ranker to a cluster that exposes PUT _ml/trained_models.

This demo's Serverless project does NOT expose that API (it answers 'no handler found'), so the upload cannot run there.
Point this script at an Elastic Cloud Hosted or self-managed cluster instead. It deliberately uses its own env vars so it
can never be aimed at the Serverless project by accident:

    ECH_ES_URL=https://<deployment>.es.<region>.<provider>.elastic-cloud.com  ECH_API_KEY=...  \
        .venv/bin/python 20_ltr_upload_eland.py

    .venv/bin/python 20_ltr_upload_eland.py --dry-run     # no cluster needed: builds and prints the LTR config

Requirements on the target cluster: an Enterprise licence (or trial), an ML node, and the same products index with
units_sold / return_rate (run 17_ltr_enrich.py against it) so the feature queries return the same values.
Unverified: whether the `semantic` feature query is accepted inside an LTR feature extractor on your version. If the upload
or the first rescore rejects it, drop `semantic_jina` from the features and retrain (18/19 take the feature list from one place).
"""
import json, os, sys, pathlib
from xgboost import XGBRanker
from eland.ml.ltr import LTRModelConfig, QueryFeatureExtractor

H = pathlib.Path(__file__).parent / "data"
META = json.loads((H / "ltr_dataset.json").read_text())["meta"]
MODEL_ID = "demo-products-ltr"

def bind(node):                      # training used {{q}}; Elastic LTR binds {{query_text}} from the rescorer params
    if isinstance(node, dict): return {k: bind(v) for k, v in node.items()}
    if isinstance(node, list): return [bind(v) for v in node]
    return "{{query_text}}" if node == "{{q}}" else node

# order matters: it must equal the column order the model was trained on
extractors = [QueryFeatureExtractor(feature_name=n, query=bind(META["feature_queries"][n])) for n in META["feature_names"]]
config = LTRModelConfig(feature_extractors=extractors)
model = XGBRanker(); model.load_model(str(H / "ltr_xgb.json"))

if "--dry-run" in sys.argv:
    print(json.dumps({"model_id": MODEL_ID, "n_trees": model.get_booster().num_boosted_rounds(),
                      "features": [{"name": e.feature_name, "query": e.query} for e in extractors]}, indent=1))
    sys.exit(0)

from elasticsearch import Elasticsearch
from eland.ml import MLModel
es = Elasticsearch(os.environ["ECH_ES_URL"], api_key=os.environ["ECH_API_KEY"])
MLModel.import_ltr_model(es_client=es, model_id=MODEL_ID, model=model, ltr_model_config=config, es_if_exists="replace")
print("uploaded", MODEL_ID)
