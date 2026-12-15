"""Scenario 'slow_burn': a recurring nightly degradation that stays below every alert threshold.

A week ago change CHG0041655 storage-vMotioned batch-prd-01 onto the shared SSD datastore ds-prod-ssd-01. Since then its
nightly DB export (04:30 UTC, 70-90 min, growing) saturates the datastore: latency 3 ms -> 25-37 ms (the datastore rule
fires at 50 ms, so it never alerts), SQLPRD01 throughput -25%, app response times +40%. No outage, no alert, no case.

Adds ~7 days of history (5-minute metrics) plus the nightly job events. Idempotent: removes its own earlier data first.
Run after 02_generate_load.py. Does not touch rules.     python3 08_slowburn.py
"""
import importlib
import random
from datetime import datetime, timedelta, timezone

from common import es, esql, bulk

g = importlib.import_module("02_generate_load")
M = g.M
random.seed(11)
NIGHT_HOUR, NIGHT_MIN, NIGHTS = 4, 30, 7
ESX = g.ESX
APPS = ["app-prd-01", "app-prd-02", "app-prd-03", "app-prd-04"]


def dur_min(i):          # job gets longer as the export grows
    return 70 + 3 * i


def shape(p):            # fast ramp up, plateau, fast ramp down
    return max(0.0, min(1.0, p * 8, (1 - p) * 8))


def main():
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    last = now.replace(hour=NIGHT_HOUR, minute=NIGHT_MIN)
    if last + M(minutes=dur_min(NIGHTS - 1) + 15) > now:
        last -= M(days=1)
    nights = [last - M(days=NIGHTS - 1 - i) for i in range(NIGHTS)]   # oldest .. newest
    change_t = nights[0] - M(hours=14)
    hist_start = nights[0] - M(days=2)

    # earliest metric already present = where the 24h backfill begins
    first = esql("FROM metrics-ops.host-demo | STATS t = MIN(@timestamp)")[0]["t"]
    hist_end = datetime.fromisoformat(first.replace("Z", "+00:00")) - M(minutes=1)
    print(f"change at {change_t:%Y-%m-%d %H:%M}Z; nights: {', '.join(f'{n:%m-%d}' for n in nights)}; history {hist_start:%m-%d %H:%M} -> {hist_end:%m-%d %H:%M}Z")

    # ---- clean up an earlier run (own data only)
    es("POST", "/logs-ops.events-demo/_delete_by_query?conflicts=proceed&refresh=true", {"query": {"term": {"labels.scenario": "slow_burn"}}})
    es("POST", "/logs-sqlserver.errorlog-demo/_delete_by_query?conflicts=proceed&refresh=true", {"query": {"term": {"labels.scenario": "slow_burn"}}})
    es("POST", "/metrics-ops.host-demo/_delete_by_query?conflicts=proceed&refresh=true",
       {"query": {"range": {"@timestamp": {"lt": first}}}})
    # last night is inside the existing backfill: replace that window so the job shows up there too
    ln0, ln1 = last - M(minutes=10), last + M(minutes=dur_min(NIGHTS - 1) + 10)
    es("POST", "/metrics-ops.host-demo/_delete_by_query?conflicts=proceed&refresh=true",
       {"query": {"range": {"@timestamp": {"gte": ln0.strftime("%Y-%m-%dT%H:%M:%SZ"), "lt": ln1.strftime("%Y-%m-%dT%H:%M:%SZ")}}}})

    # batch-prd-01 sits on esx-prod-02 after the manual migration in the 24h backfill
    g.MOVES["batch-prd-01"].append((now - M(hours=17) + M(minutes=15), "esx-prod-02"))

    # ---- the storage change
    g.SCEN[0] = "slow_burn"
    g.ev(change_t, g.MGMT["vmware"], "vm-storage-migrated",
         "Relocated virtual machine batch-prd-01 from datastore ds-prod-hdd-02 to ds-prod-ssd-01 (CHG0041655: consolidate batch storage onto the SSD tier)",
         cat="configuration", provider="vpxd",
         **{"ops.vm.name": "batch-prd-01", "ops.change.id": "CHG0041655", "ops.storage.source_datastore": "ds-prod-hdd-02",
            "ops.storage.dest_datastore": "ds-prod-ssd-01", "user.name": "svc_change@corp.local"})

    # ---- nightly job: events + metric effects
    for i, t0 in enumerate(nights):
        d = dur_min(i)
        t1 = t0 + M(minutes=d)
        amp = 22 + 2 * i                      # added datastore latency at plateau (ms): peak ~25-37 ms, always < 50
        gb = 410 + 16 * i
        g.ev(t0 + M(seconds=5), g.FLEET["batch-prd-01"], "batch-job-started",
             "CRON[2214]: (svc_etl) CMD (/opt/etl/nightly_db_export.sh) - job nightly-db-export started", provider="cron",
             **{"ops.job.name": "nightly-db-export"})
        g.ev(t1, g.FLEET["batch-prd-01"], "batch-job-finished",
             f"nightly_db_export.sh: job nightly-db-export finished in {d} min, exported {gb} GB to /mnt/export (exit 0)", provider="cron",
             **{"ops.job.name": "nightly-db-export", "ops.job.duration_min": float(d), "ops.job.exported_gb": float(gb)})
        for j in range(0 if i == 0 else 1 + i // 3):   # SQL slow-I/O warnings appear from the second night on
            tj = t0 + M(minutes=random.randint(15, d - 15))
            g.ev(tj, g.FLEET["SQLPRD01"], "sql-slow-io",
                 f"SQL Server has encountered {random.randint(2, 6)} occurrence(s) of I/O requests taking longer than 15 seconds to complete on file "
                 "[G:\\SQLData\\OrdersDB.mdf] in database [OrdersDB] (5).", code=833, sev="warning", provider="MSSQLSERVER", sql=True,
                 **{"sqlserver.ag.name": "AG-PROD"})
        g.effect(ESX, "ops.datastore.latency_ms", t0, t1, lambda p, v, a=amp: v + a * shape(p) * random.uniform(0.9, 1.1))
        g.effect(["batch-prd-01"], "system.cpu.total.pct", t0, t1, lambda p, v: v + 38 * shape(p))
        g.effect(["batch-prd-01"], "system.diskio.latency_ms", t0, t1, lambda p, v, a=amp: v + 0.7 * a * shape(p))
        g.effect(["SQLPRD01"], "system.diskio.latency_ms", t0, t1, lambda p, v, a=amp: v + 0.8 * a * shape(p))
        g.effect(["SQLPRD01"], "ops.sql.io_stall_ms", t0, t1, lambda p, v, k=i: v + (500 + 70 * k) * shape(p))
        g.effect(["SQLPRD01"], "ops.sql.batch_requests_per_sec", t0, t1, lambda p, v: v * (1 - 0.25 * shape(p)))
        g.effect(APPS, "ops.app.response_ms", t0, t1, lambda p, v, k=i: v * (1 + (0.34 + 0.01 * k) * shape(p)))

    # ---- metrics: week of history (5 min) + last night's window (2 min, replacing the deleted docs)
    g.metric_docs(hist_start, hist_end, step=300)
    g.metric_docs(ln0, ln1, step=120)
    out = g.finalize()
    out = [x for x in out if x[0] <= datetime.now(timezone.utc)]
    n_m = sum(1 for _, s, _ in out if s == g.MET)
    print(f"loading {len(out)} docs ({n_m} metric docs, {len(out) - n_m} events)...")
    ok, bad = bulk([(s, d) for _, s, d in out])
    print(f"indexed {ok}, failed {bad}")


if __name__ == "__main__":
    main()
