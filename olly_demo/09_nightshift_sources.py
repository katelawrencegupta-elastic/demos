"""Create the NightShift sources for the ops demo (one per data type; idempotent by title)."""
import json
from common import kb

SOURCES = [
    {"title": "Ops events and SQL Server logs",
     "description": "Hypervisor, cloud and guest OS events (reboots, HA restarts, migrations, storage changes, batch jobs) plus SQL Server / WSFC error log, for a hybrid VMware, Nutanix and AWS fleet.",
     "esql": "FROM logs-ops.events-*, logs-sqlserver.errorlog-*", "tags": ["olly-demo", "logs"]},
    {"title": "Ops host metrics",
     "description": "2-5 minute CPU, memory, disk and datastore latency, SQL throughput and I/O stalls, and app response/5xx for VMs, EC2 instances and hypervisor hosts.",
     "esql": "FROM metrics-ops.host-*", "tags": ["olly-demo", "metrics"]},
    {"title": "Ops service traces",
     "description": "APM-style distributed traces (web-frontend -> order-service -> inventory-service, SQL Server AG-PROD, payment provider): transactions and spans with durations, outcomes and service versions.",
     "esql": "FROM traces-apm-*", "tags": ["olly-demo", "traces"]},
    {"title": "Ops capacity and network metrics",
     "description": "10-minute filesystem usage, TCP retransmits, hypervisor NIC error counters and AWS EBS burst balance / queue length for the ops fleet.",
     "esql": "FROM metrics-ops.capacity-*", "tags": ["olly-demo", "metrics"]},
    {"title": "Ops application metrics",
     "description": "5-minute JVM heap and GC pauses for order-service hosts, Redis cache memory and hit ratio, catalog query rate and network egress on SQL Server.",
     "esql": "FROM metrics-ops.application-*", "tags": ["olly-demo", "metrics"]},
]
ex = lambda t, p: kb("POST", "/api/agent_builder/tools/_execute", {"tool_id": t, "tool_params": p})["results"][0]
have = {s["title"] for s in ex("observability.nightshift.source_list", {})["data"]["sources"]}
for s in SOURCES:
    if s["title"] in have:
        print("exists:", s["title"]); continue
    r = ex("observability.nightshift.source_create", s)
    print(json.dumps(r.get("data", r))[:500])
