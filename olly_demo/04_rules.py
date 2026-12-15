"""Create Kibana alerting rules (ES|QL) for reboots, cluster failovers, HA restarts, storage latency (idempotent).

Rules are tagged 'olly-demo'; rerunning replaces them. They evaluate every minute over a rolling window, so they fire
when you replay an incident:  python3 02_generate_load.py --replay sql_failover
"""
import sys
from common import kb

TAG = "olly-demo"
WORKFLOW_ID = "alert-to-rca-case"
# Rules that open an RCA case (one per distinct incident type, so one incident does not open a case per rule).
# Needs workflow registered by 06_workflows.py; pass --no-workflow to skip.
CASE_RULES = {"[Demo] SQL Always On AUTOMATIC failover", "[Demo] Hypervisor host failure - VMs restarted by HA",
              "[Demo] Guest OOM / kernel panic", "[Demo] AWS EC2 system status check failed"}
EVT, SQLS, MET = "logs-ops.events-*", "logs-sqlserver.errorlog-*", "metrics-ops.host-*"

RULES = [
    ("[Demo] Unexpected reboot (unclean boot)", 10,
     f'FROM {EVT} METADATA _id | WHERE event.action == "system-boot" AND ops.boot.previous_shutdown == "unclean" '
     '| STATS reboots = COUNT(*) BY host.name, ops.platform | WHERE reboots > 0'),
    ("[Demo] SQL Always On AUTOMATIC failover", 10,
     f'FROM {SQLS} | WHERE event.code == "1480" AND message LIKE "*automatic failover*" AND message LIKE "*to \\"PRIMARY\\"*" '
     '| STATS failovers = COUNT(*) BY sqlserver.ag.name, host.name | WHERE failovers > 0'),
    ("[Demo] WSFC node evicted from cluster", 10,
     f'FROM {SQLS} | WHERE event.code == "1135" | STATS evictions = COUNT(*) BY ops.wsfc.node | WHERE evictions > 0'),
    ("[Demo] Hypervisor host failure - VMs restarted by HA", 10,
     f'FROM {EVT} | WHERE event.action == "vm-ha-restart" '
     '| STATS vms_restarted = COUNT_DISTINCT(ops.vm.name) BY ops.failed_host, ops.platform | WHERE vms_restarted > 0'),
    ("[Demo] Datastore latency high (>50 ms)", 5,
     f'FROM {MET} | WHERE ops.datastore.latency_ms IS NOT NULL '
     '| STATS avg_latency_ms = ROUND(AVG(ops.datastore.latency_ms), 1) BY ops.datastore.name | WHERE avg_latency_ms > 50'),
    ("[Demo] SQL Always On replica not synchronizing", 5,
     f'FROM {MET} | WHERE ops.sql.ag.sync_state IS NOT NULL AND ops.sql.ag.sync_state != "SYNCHRONIZED" '
     '| STATS samples = COUNT(*) BY host.name, ops.sql.ag.sync_state | WHERE samples > 0'),
    ("[Demo] AWS EC2 system status check failed", 10,
     f'FROM {EVT} | WHERE event.action == "ec2-status-check-failed" | STATS failures = COUNT(*) BY ops.vm.name | WHERE failures > 0'),
    ("[Demo] Guest OOM / kernel panic", 10,
     f'FROM {EVT} | WHERE event.action IN ("oom-kill", "kernel-panic", "machine-check") '
     '| STATS events = COUNT(*) BY host.name, event.action | WHERE events > 0'),
]


def main():
    only = sys.argv[sys.argv.index("--only") + 1].lower() if "--only" in sys.argv else None  # e.g. --only reboot
    old = kb("GET", f"/api/alerting/rules/_find?per_page=100&search={TAG}&search_fields=tags")
    for r in old.get("data", []):
        kb("DELETE", f"/api/alerting/rule/{r['id']}")
    if old.get("data"):
        print(f"removed {len(old['data'])} existing demo rules")
    for name, win, q in RULES:
        if only and only not in name.lower():
            continue
        body = {"name": name, "rule_type_id": ".es-query", "consumer": "alerts", "tags": [TAG], "schedule": {"interval": "1m"},
                "params": {"searchType": "esqlQuery", "esqlQuery": {"esql": q}, "timeField": "@timestamp", "size": 100,
                           "threshold": [0], "thresholdComparator": ">", "timeWindowSize": win, "timeWindowUnit": "m"},
                "actions": ([{"id": "system-connector-.workflows", "params": {"subAction": "run", "subActionParams": {"workflowId": WORKFLOW_ID, "summaryMode": False}}}]
                            if name in CASE_RULES and "--no-workflow" not in sys.argv else [])}
        r = kb("POST", "/api/alerting/rule", body)
        print(f"created {r['id']}  {name}  (window {win}m){'  -> RCA case workflow' if r['actions'] else ''}")


if __name__ == "__main__":
    main()
