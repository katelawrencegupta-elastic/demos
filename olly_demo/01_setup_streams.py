"""Create index templates -> data streams for the ops demo (idempotent)."""
from common import es

STREAMS = {
    "ops-events-demo":   ("logs-ops.events-*",       "Hypervisor, cloud and guest OS events"),
    "ops-sqlserver-demo": ("logs-sqlserver.errorlog-*", "SQL Server error log + Windows Failover Clustering events"),
    "ops-host-demo":     ("metrics-ops.host-*",      "VM / EC2 / hypervisor host metrics"),
}

for name, (pattern, desc) in STREAMS.items():
    es("PUT", f"/_index_template/{name}", {
        "index_patterns": [pattern],
        "data_stream": {},
        "priority": 500,
        "_meta": {"description": desc, "demo": "olly_demo"},
        "template": {"mappings": {
            "dynamic_templates": [{"strings_as_keyword": {
                "match_mapping_type": "string", "unmatch": "message",
                "mapping": {"type": "keyword", "ignore_above": 1024}}}],
            "properties": {
                "@timestamp": {"type": "date"},
                "message": {"type": "match_only_text"},
                "data_stream": {"properties": {
                    "type": {"type": "constant_keyword"},
                    "dataset": {"type": "constant_keyword"},
                    "namespace": {"type": "constant_keyword"}}},
            }}},
    })
    print(f"template {name}: {pattern}")

print("Data streams are created on first write.")
