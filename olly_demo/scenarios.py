"""NightShift empty-state / coverage-gap test scenarios.  RUN ONLY AGAINST A SEPARATE TEST PROJECT.

  python3 setup_env.py .env.test https://<test-project>.es.<region>.aws.elastic.cloud:443   # one-time, prompts for key
  ENV_FILE=.env.test python3 scenarios.py sparse-logs         # Scenario 1C
  ENV_FILE=.env.test python3 scenarios.py reboots-only-rules  # Scenario 2C
  ENV_FILE=.env.test python3 scenarios.py status              # ground truth to compare against NightShift's answer

Refuses to run if ENV_FILE is unset (that is the main demo project) or if the target already holds data.
"""
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

if not os.environ.get("ENV_FILE") or os.environ["ENV_FILE"] == ".env":
    raise SystemExit("Refusing to run: ENV_FILE is not set to a separate test project (this would modify the main demo project).")

from common import ES_URL, es, kb, bulk  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
run = lambda *a: subprocess.run([sys.executable, *a], cwd=HERE, check=True)


def inventory():
    ds = es("GET", "/_data_stream/logs-*,metrics-*,traces-*", ok_404=True) or {}
    out = []
    for d in ds.get("data_streams", []):
        if d["name"].startswith((".", "logs-elastic_cloud", "traces-agent_builder")):
            continue
        n = es("POST", f"/{d['name']}/_count")["count"]
        out.append((d["name"], n))
    rules = kb("GET", "/api/alerting/rules/_find?per_page=100").get("data", [])
    alerts = es("POST", "/.alerts-*/_count", ok_404=True)
    return out, rules, (alerts or {}).get("count", 0)


def status():
    streams, rules, n_alerts = inventory()
    print(f"project: {ES_URL}")
    print("data streams (logs/metrics/traces, excl. platform):", streams or "none")
    print(f"alert rules: {len(rules)}", [r["name"] for r in rules])
    print(f"alert history documents: {n_alerts}")


def require_empty():
    streams, rules, n_alerts = inventory()
    if streams or rules:
        raise SystemExit(f"Refusing: target project is not empty (streams={streams}, rules={len(rules)}). Use a fresh project.")


def sparse_logs():
    """Scenario 1C: exactly one data stream with a handful of docs: no metrics, no SQL log stream, no traces, no rules."""
    require_empty()
    run("01_setup_streams.py")  # templates only (no data); only logs-ops.events-demo will actually get created
    now = datetime.now(timezone.utc)
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def doc(mins_ago, host, action, msg, **kw):
        d = {"@timestamp": iso(now - timedelta(minutes=mins_ago)), "message": msg, "event.action": action, "host.name": host,
             "ops.vm.name": host, "ops.platform": "vmware", "ops.cluster": "PROD-CL01", "ops.role": "web", "host.os.family": "linux",
             "event.dataset": "ops.events", "data_stream.type": "logs", "data_stream.dataset": "ops.events", "data_stream.namespace": "demo"}
        d.update(kw)
        return ("logs-ops.events-demo", d)

    docs = [
        doc(115, "web-prd-01", "system-shutdown", "systemd[1]: Shutting down. (planned reboot; change CHG0041872)", **{"ops.reboot.planned": True, "ops.change.id": "CHG0041872"}),
        doc(113, "web-prd-01", "system-boot", "-- Boot 1a2b3c4d -- systemd[1]: Reached target Multi-User System.", **{"ops.boot.previous_shutdown": "clean"}),
        doc(80, "app-prd-02", "vm-migrated", "Migration of virtual machine app-prd-02 from esx-prod-01 to esx-prod-02 completed (DRS)", **{"ops.migration.type": "drs"}),
        doc(42, "web-prd-03", "oom-kill", "Out of memory: Killed process 18342 (java)", **{"log.level": "critical"}),
        doc(41, "web-prd-03", "system-boot", "-- Boot 9f8e7d6c -- systemd[1]: Reached target Multi-User System.", **{"ops.boot.previous_shutdown": "unclean", "log.level": "warning"}),
    ]
    ok, bad = bulk(docs)
    print(f"Scenario 1C loaded: {ok} docs into logs-ops.events-demo (failed {bad}); nothing else.")
    print("Expected from NightShift: names that single stream, says ~5 docs over ~2h, says it cannot assess metrics, SQL/WSFC, storage, "
          "EC2 or alert coverage; no root-cause claims beyond those 5 events.")


def reboots_only_rules():
    """Scenario 2C: full dataset, but the ONLY alert rule is reboots; no alert history (no replay is run)."""
    require_empty()
    run("01_setup_streams.py")
    run("02_generate_load.py")                       # 24h backfill, no replay -> no alerts fire
    run("04_rules.py", "--only", "reboot", "--no-workflow")  # a single rule: unexpected reboot
    print("Scenario 2C ready: full telemetry, 1 alert rule (reboots), no alert history.")
    print("Expected from NightShift: confirms logs + metrics are ingested; lists exactly one rule (unexpected reboot); flags NO coverage for "
          "SQL Always On failover / WSFC eviction, storage (datastore) latency, hypervisor host failure / HA restarts and EC2 status checks; "
          "says there is no alert history so it cannot judge noise or firing rate.")


CMDS = {"status": status, "sparse-logs": sparse_logs, "reboots-only-rules": reboots_only_rules}
if len(sys.argv) < 2 or sys.argv[1] not in CMDS:
    raise SystemExit(f"usage: ENV_FILE=.env.test python3 scenarios.py {{{'|'.join(CMDS)}}}")
CMDS[sys.argv[1]]()
