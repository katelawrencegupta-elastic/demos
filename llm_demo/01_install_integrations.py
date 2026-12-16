#!/usr/bin/env python3
"""Install the Elastic integrations whose dashboards, mappings, ingest pipelines and
alert-rule templates the demo relies on. Assets only: no agents or policies needed,
because 02_generate_data.py writes documents straight into the integration data streams."""
from common import kb

PACKAGES = ["aws_bedrock", "openai", "anthropic_metrics"]

for p in PACKAGES:
    r = kb("POST", f"/api/fleet/epm/packages/{p}", {"force": True})
    kinds = {}
    for it in r.get("items", []):
        kinds[it["type"]] = kinds.get(it["type"], 0) + 1
    print(f"{p}: installed -> {kinds}")
