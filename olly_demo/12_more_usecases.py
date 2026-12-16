"""Three more NightShift use cases (metrics+events, traces+events, logs+metrics), each with a decoy.

  UC4 noisy neighbor      a reporting VM (rpt-prd-01, CHG0041802, 5 days ago) is DRS-placed on esx-prod-01. Its month-end job runs ~09:30-11:00 UTC every day at
                          ~95% CPU on 16 vCPUs with no limit: esx-prod-01 CPU ready goes ~1% -> ~13% for the 4 other VMs there (web-prd-01, app-prd-01, cache-prd-01,
                          SQLPRD02) and app-prd-01 / web-prd-01 response time climbs +50-70%. Peers on other hosts are unaffected. No alert covers CPU ready.
                          Decoy: esx-prod-04 backup window (01:00-01:45, STD-CHG-0012): host CPU +22 and a mild CPU ready bump, but no application impact.
  UC5 bad deploy, partial   pricing-service 2.8.0 (dep-88377, ~26 h ago) is a canary that was never promoted: it runs on aws-api-02 only (us-east-1b), with
                          pricing.db.pool.max-size cut 40 -> 4. ~25% of its requests wait 3 s for a DB connection and return 503. cart-service error rate is ~8%
                          overall (under a typical 10% alert), nearly all behind one node and one AZ. No alert covers it.
                          Decoy: cart-service 2.3.2 (dep-88391, ~20 h ago, all nodes) is a harmless deploy that happens AFTER the errors began.
  UC6 silent backup fail  change CHG0041910 (rotate svc_sqlbackup password + NAS ACL, ~5 days ago) makes every SQLPRD01 backup fail with OS error 5 (access denied):
                          the nightly full (01:00) and the 15-min log backups. Since then the log can never truncate: used log grows ~1 GB/h, 4 autogrow events (each
                          one stalls log send to the AG secondary), last good full backup is 4+ days old. AG stays SYNCHRONIZED, so no alert. RPO is effectively days.
                          Decoy: SQLPRD02 logs 'backup skipped: not the preferred backup replica' every night at 01:00 (info, by design).

New data: stream metrics-ops.platform-demo (source "Ops platform metrics"), events in both log streams, pricing-service / cart-service spans in traces-apm-demo.
Run after 02 and 10 (11 is independent).  Idempotent.     python3 12_more_usecases.py
"""
import importlib
import math
import random
from datetime import datetime, timezone

from common import es, kb, bulk

c = importlib.import_module("10_conditions")      # trace helpers + templates
g = c.g
M, iso, hx, now = g.M, g.iso, c.hx, c.now
random.seed(53)
PLAT = "metrics-ops.platform-demo"
SCENS = ["uc_neighbor", "uc_baddeploy", "uc_backupfail"]
DAYS = 7
START = now - M(days=DAYS)
day_at = lambda d, h, m=0: (now - M(days=d)).replace(hour=h, minute=m, second=0)

# --------------------------------------------------------------------------- UC4: noisy neighbor
T_RPT = day_at(5, 9, 0)
RPT = g.ent("rpt-prd-01", "vmware", "linux", "reporting", "PROD-CL01", host="esx-prod-01")
ON_ESX01 = ["web-prd-01", "app-prd-01", "cache-prd-01", "SQLPRD02"]       # placement from 02: index % 4 -> esx-prod-01
PEERS = ["web-prd-02", "app-prd-02", "app-prd-03"]                        # on other hosts: the control group
ON_ESX04 = ["web-prd-04", "app-prd-04"]                                   # decoy host
JOBS = []                                                                # (start, end) of the daily month-end job


def build_jobs():
    for d in range(DAYS + 1):
        s = day_at(d, 9, 30) + M(minutes=random.randint(-4, 4))
        if s > T_RPT + M(minutes=20) and s <= now:
            JOBS.append((s, s + M(minutes=random.randint(84, 96))))


def in_job(ts):
    return any(a <= ts < b for a, b in JOBS)


def ramp(ts, wins):
    """0..1 envelope inside any window (quick rise, quick fall)."""
    for a, b in wins:
        if a <= ts < b:
            return min(1.0, (ts - a).total_seconds() / 240, (b - ts).total_seconds() / 240)
    return 0.0


BACKUP_WINS = []        # esx-prod-04 backup windows (decoy)


def uc4_events():
    g.SCEN[0] = "uc_neighbor"
    vc = g.MGMT["vmware"]
    g.ev(T_RPT - M(minutes=35), vc, "config-change", "CHG0041802: virtual machine rpt-prd-01 created in PROD-CL01 (16 vCPU, 64 GB, CPU limit: none, reservation: none)",
         cat="configuration", provider="vpxd", **{"ops.change.id": "CHG0041802", "ops.vm.name": "rpt-prd-01", "user.name": "svc_change@corp.local"})
    g.ev(T_RPT + M(minutes=12), vc, "vm-migrated", "Migration of virtual machine rpt-prd-01 from esx-prod-03 to esx-prod-01 completed (DRS)", cat="configuration", provider="vpxd",
         **{"ops.vm.name": "rpt-prd-01", "ops.migration.type": "drs", "ops.migration.source_host": "esx-prod-03", "ops.migration.dest_host": "esx-prod-01",
            "ops.migration.duration_ms": 21400})
    for s, e in JOBS:
        g.ev(s, RPT, "batch-job-start", "cron[1204]: (reports) CMD (/opt/reports/month-end-reporting.sh --parallel 16)", provider="cron", **{"ops.batch.job": "month-end-reporting"})
        if e <= now:
            g.ev(e, RPT, "batch-job-end", "month-end-reporting.sh finished: 16 workers, exit 0", provider="cron", **{"ops.batch.job": "month-end-reporting"})
    # decoy: nightly backup window on esx-prod-04, a standing change, no impact
    for d in range(DAYS + 1):
        s = day_at(d, 1, 0)
        BACKUP_WINS.append((s, s + M(minutes=45)))
        if s + M(minutes=45) <= now:
            g.ev(s, vc, "backup-job-start", "Backup job 'PROD-CL01-nightly' started for VMs on esx-prod-04 (standing change STD-CHG-0012)", cat="configuration", provider="backup",
                 **{"ops.change.id": "STD-CHG-0012", "ops.backup.job": "PROD-CL01-nightly", "ops.hypervisor.host": "esx-prod-04"})
            g.ev(s + M(minutes=45), vc, "backup-job-end", "Backup job 'PROD-CL01-nightly' completed successfully", cat="configuration", provider="backup",
                 **{"ops.change.id": "STD-CHG-0012", "ops.backup.job": "PROD-CL01-nightly", "ops.hypervisor.host": "esx-prod-04"})
    g.SCEN[0] = None


# --------------------------------------------------------------------------- UC5: bad canary, partial outage
DEPLOY_P = now - M(hours=26)            # pricing-service 2.8.0 canary on aws-api-02
DEPLOY_C = now - M(hours=20)            # cart-service 2.3.2 everywhere (decoy, harmless)
PRC = ["aws-api-01", "aws-api-02", "aws-api-03"]
CART_WEB = ["aws-web-01", "aws-web-02", "aws-web-03"]
FAIL_P = 0.25


def uc5_events():
    g.SCEN[0] = "uc_baddeploy"
    ci = g.ent("ci-cd", "aws", "ci", "mgmt", "prod-pipeline", kind="mgmt")
    g.ev(DEPLOY_P, ci, "deployment", "Deployment started: pricing-service 2.8.0 (previous 2.7.4), strategy canary: 1/3 nodes (aws-api-02). Config change: pricing.db.pool.max-size 40 -> 4",
         cat="configuration", provider="github-actions",
         **{"ops.service.name": "pricing-service", "ops.deploy.version": "2.8.0", "ops.deploy.previous_version": "2.7.4", "ops.deploy.id": "dep-88377", "user.name": "github-actions"})
    g.ev(DEPLOY_P + M(minutes=6), ci, "deployment", "Rollout paused: pricing-service 2.8.0 at 1/3 nodes, waiting for manual promotion (approval timeout 7d)",
         cat="configuration", provider="github-actions", sev="warning", **{"ops.service.name": "pricing-service", "ops.deploy.id": "dep-88377"})
    g.ev(DEPLOY_C, ci, "deployment", "Deployment complete: cart-service 2.3.2 (previous 2.3.1) rolled out to production, 3/3 nodes healthy. Change: update dependency versions",
         cat="configuration", provider="github-actions",
         **{"ops.service.name": "cart-service", "ops.deploy.version": "2.3.2", "ops.deploy.previous_version": "2.3.1", "ops.deploy.id": "dep-88391", "user.name": "github-actions"})
    g.SCEN[0] = None


def cart_request(t0):
    tid, web, node = hx(32), random.choice(CART_WEB), random.choice(PRC)
    ftx, ptx = hx(16), hx(16)
    ms = lambda x: M(microseconds=int(x * 1000))
    canary = node == "aws-api-02" and t0 >= DEPLOY_P
    bad = canary and random.random() < FAIL_P
    n0 = len(c.TDOCS)
    r = random.uniform(1, 3)
    c.span(t0 + ms(1), "cart-service", web, tid, ftx, ftx, "GET cart:{id}", "cache", "redis", r, "redis")
    db = 3000.0 + random.uniform(0, 12) if bad else random.uniform(5, 10)
    pd = db + random.uniform(4, 8)
    sid = c.span(t0 + ms(2 + r), "cart-service", web, tid, ftx, ftx, "GET pricing-service/price", "external", "http", pd + 4, "pricing-service:8080",
                 "failure" if bad else "success", 503 if bad else 200)
    pt = t0 + ms(4 + r)
    c.span(pt + ms(2), "pricing-service", node, tid, ptx, ptx, "SELECT price FROM dbo.PriceList WHERE sku = @p0", "db", "mssql", db, "mssql:AG-PROD-LSN",
           "failure" if bad else "success")
    c.tx(pt, "pricing-service", node, tid, sid, ptx, "GET /price", pd, "failure" if bad else "success", 503 if bad else 200, 1)
    c.tx(t0, "cart-service", web, tid, None, ftx, "GET /cart/{id}", r + pd + 10, "failure" if bad else "success", 503 if bad else 200, 2)
    for d in c.TDOCS[n0:]:                        # per-service version + AZ (the evidence that localizes the fault)
        if d["service.name"] == "cart-service":
            d["service.version"] = "2.3.2" if t0 >= DEPLOY_C else "2.3.1"
        elif d["service.name"] == "pricing-service":
            d["service.version"] = "2.8.0" if canary else "2.7.4"
        d["cloud.availability_zone"] = g.FLEET[d["host.name"]]["az"]
    if bad and random.random() < 0.12:
        g.SCEN[0] = "uc_baddeploy"
        g.ev(pt + ms(pd), g.FLEET[node], "app-error", "HikariPool-1 - Connection is not available, request timed out after 3000ms (total=4, active=4, idle=0, waiting=31)",
             sev="error", outcome="failure", provider="pricing-service", **{"ops.service.name": "pricing-service"})
        g.SCEN[0] = None


def uc5_traces():
    t = c.TRACE_START
    while t <= now:
        k = 0.7 + 0.6 * math.sin((t.hour + t.minute / 60 - 8) / 24 * 2 * math.pi) ** 2
        for _ in range(int(2.0 * k) + (random.random() < (2.0 * k) % 1)):
            cart_request(t + M(seconds=random.uniform(0, 59)))
        t += M(minutes=1)


# --------------------------------------------------------------------------- UC6: silent backup failure
T_CHG = day_at(5, 22, 15)
LADDER = [40, 60, 90, 130, 180]                       # log file size (GB) after each autogrow
GROW_GB_PER_H = 1.0
AUTOGROWS = []                                        # times the log autogrows (each stalls log send)
LAST_FULL = None


def used_gb(ts):
    if ts < T_CHG:
        return 12 + random.gauss(0, 0.4)
    return 12 + GROW_GB_PER_H * (ts - T_CHG).total_seconds() / 3600


def size_gb(ts):
    u = (12 + GROW_GB_PER_H * max(0.0, (ts - T_CHG).total_seconds() / 3600))
    return next(s for s in LADDER if u / s <= 0.85)


def build_autogrows():
    t = T_CHG
    prev = size_gb(t)
    while t <= now:
        s = size_gb(t)
        if s != prev:
            AUTOGROWS.append((t, prev, s))
            prev = s
        t += M(minutes=5)


def hours_since_full(ts):
    last = ts.replace(hour=1, minute=0, second=0, microsecond=0)
    if last > ts:
        last -= M(days=1)
    if ts >= T_CHG:
        last = min(last, LAST_FULL)
    return (ts - last).total_seconds() / 3600


def uc6_events():
    global LAST_FULL
    g.SCEN[0] = "uc_backupfail"
    s1, s2 = g.FLEET["SQLPRD01"], g.FLEET["SQLPRD02"]
    first_fail = T_CHG.replace(hour=1, minute=0) + M(days=1)
    LAST_FULL = first_fail - M(days=1)
    g.ev(T_CHG, s1, "config-change", "CHG0041910: password rotated for CORP\\svc_sqlbackup; ACL on \\\\bkp-nas01\\sql updated (old service account removed)", cat="configuration",
         provider="change-agent", **{"ops.change.id": "CHG0041910", "user.name": "svc_change@corp.local"})
    ex = {"user.name": "CORP\\svc_sqlbackup", "event.category": "database"}
    t = START.replace(minute=START.minute // 15 * 15, second=0, microsecond=0)
    while t <= now:
        if t < T_CHG:                                                         # healthy log backups every 15 min
            g.ev(t + M(seconds=random.randint(2, 9)), s1, "backup-succeeded", f"Log was backed up. Database: OrdersDB, creation date(time): 2026/09/02(03:11:40), first LSN: {random.randint(10**7, 10**8)}:{random.randint(100, 999)}:1, "
                     "number of dump devices: 1, device information: (FILE=1, TYPE=DISK: {\\\\bkp-nas01\\sql\\OrdersDB_log.trn}).", code=18265, provider="MSSQLSERVER", sql=True, **ex)
        else:
            g.ev(t + M(seconds=random.randint(2, 9)), s1, "backup-failed", "BACKUP failed to complete the command BACKUP LOG OrdersDB. Backup device '\\\\bkp-nas01\\sql\\OrdersDB_log.trn' failed: "
                 "Operating system error 5(Access is denied.).", code=3041, outcome="failure", sev="error", provider="MSSQLSERVER", sql=True, **ex)
        t += M(minutes=15)
    for d in range(DAYS + 1):
        tf = day_at(d, 1, 0) + M(seconds=3)
        if tf > now:
            continue
        if tf < T_CHG:
            g.ev(tf + M(minutes=17), s1, "backup-succeeded", "Database backed up. Database: OrdersDB, creation date(time): 2026/09/02(03:11:40), pages dumped: 5120733, first LSN: 91883:412:37, "
                 "full backup, number of dump devices: 1, device information: (FILE=1, TYPE=DISK: {\\\\bkp-nas01\\sql\\OrdersDB_full.bak}).", code=18264, provider="MSSQLSERVER", sql=True, **ex)
        else:
            g.ev(tf, s1, "backup-failed", "BackupDiskFile::CreateMedia: Backup device '\\\\bkp-nas01\\sql\\OrdersDB_full.bak' failed to create. Operating system error 5(Access is denied.).",
                 code=18204, outcome="failure", sev="error", provider="MSSQLSERVER", sql=True, **ex)
            g.ev(tf + M(seconds=1), s1, "backup-failed", "BACKUP failed to complete the command BACKUP DATABASE OrdersDB. Check the backup application log for detailed messages.",
                 code=3041, outcome="failure", sev="error", provider="MSSQLSERVER", sql=True, **ex)
        # decoy: the secondary skips its nightly backup by design
        g.ev(tf, s2, "backup-skipped", "Backup of database 'OrdersDB' skipped on this replica: not the preferred backup replica for availability group 'AG-PROD' (preference: primary). No action required.",
             provider="MSSQLSERVER", sql=True, **{"sqlserver.ag.name": "AG-PROD"})
    for ts, a, b in AUTOGROWS:
        g.ev(ts, s1, "sql-autogrow", f"Autogrow of file 'OrdersDB_log' in database 'OrdersDB' took {random.randint(14000, 31000)} milliseconds ({a} GB -> {b} GB). "
             "Consider using ALTER DATABASE to set a smaller FILEGROWTH for this file.", code=5144, sev="warning", provider="MSSQLSERVER", sql=True, **{"sqlserver.ag.name": "AG-PROD"})
    g.SCEN[0] = None


# --------------------------------------------------------------------------- platform metrics
def platform_metrics():
    docs = []
    stamp = {"data_stream.type": "metrics", "data_stream.dataset": "ops.platform", "data_stream.namespace": "demo", "event.dataset": "ops.platform"}

    def md(ts, name, **f):
        d = g.base(ts, g.FLEET[name]); d.pop("labels.scenario", None)
        d["@timestamp"] = iso(d.pop("_ts")); d.update(stamp); d.update({k: round(v, 3) if isinstance(v, float) else v for k, v in f.items()})
        docs.append(d)

    t = START
    while t <= now:
        ts = t + M(seconds=random.randint(0, 30))
        k = g.diurnal(ts)
        job = ramp(ts, JOBS)
        bk = ramp(ts, BACKUP_WINS)
        # ---- UC4 hypervisors
        for h in g.ESX:
            cpu = 46 * k + random.gauss(0, 2)
            ready = max(0.1, random.gauss(0.7, 0.15))
            if h == "esx-prod-01":
                cpu += 34 * job; ready += 8.5 * job
            if h == "esx-prod-04":
                cpu += 22 * bk; ready += 2.2 * bk                                    # decoy
            md(ts, h, **{"system.cpu.total.pct": min(cpu, 100.0), "ops.cpu.ready.pct": ready})
        for n in ON_ESX01 + PEERS + ON_ESX04:
            base_cpu = {"web": 26, "app": 36, "cache": 13, "sql": 30}[g.FLEET[n]["role"]] * k
            ready = max(0.1, random.gauss(0.9, 0.2))
            if n in ON_ESX01:
                ready += random.gauss(12.0, 2.2) * job
            if n in ON_ESX04:
                ready += random.gauss(2.6, 0.5) * bk                                 # decoy: mild bump
            f = {"system.cpu.total.pct": max(1.0, min(base_cpu + random.gauss(0, 2.5), 100.0)), "ops.cpu.ready.pct": ready}
            if g.FLEET[n]["role"] in ("web", "app"):
                resp = (120 if g.FLEET[n]["role"] == "app" else 80) + random.gauss(0, 10)
                if n in ("app-prd-01", "web-prd-01"):
                    resp *= 1 + (0.7 if n == "app-prd-01" else 0.5) * job * min(1.0, ready / 12)
                f["ops.app.response_ms"] = max(20.0, resp)
            md(ts, n, **f)
        if ts >= T_RPT + M(minutes=15):
            md(ts, "rpt-prd-01", **{"system.cpu.total.pct": min(100.0, 4 + 91 * job + random.gauss(0, 1.5)), "ops.cpu.ready.pct": max(0.1, 0.4 + 1.8 * job + random.gauss(0, 0.2)),
                                    "system.memory.used.pct": 22 + 40 * job + random.gauss(0, 1)})
        # ---- UC6 SQL backups / AG
        gb = used_gb(ts)
        sz = size_gb(ts) if ts >= T_CHG else 40
        since_log = (ts - T_CHG).total_seconds() / 60 + random.uniform(0, 15) if ts >= T_CHG else (ts.minute % 15) + random.random()
        grow_m = min([(ts - a).total_seconds() / 60 for a, _, _ in AUTOGROWS if a <= ts] or [999])
        sendq = max(5.0, random.gauss(60, 20)) + (19000 * math.exp(-grow_m / 6) if grow_m < 40 else 0)
        redoq = max(5.0, random.gauss(45, 15)) + (9000 * math.exp(-max(0, grow_m - 1.5) / 9) if grow_m < 50 else 0)
        md(ts, "SQLPRD01", **{"ops.sql.log_used.gb": gb, "ops.sql.log_size.gb": float(sz), "ops.sql.log_used.pct": 100 * gb / sz,
                              "ops.sql.minutes_since_log_backup": since_log, "ops.sql.hours_since_full_backup": hours_since_full(ts),
                              "ops.sql.ag.log_send_queue_kb": sendq, "ops.sql.ag.sync_state": "SYNCHRONIZED"})
        md(ts, "SQLPRD02", **{"ops.sql.ag.redo_queue_kb": redoq, "ops.sql.ag.sync_state": "SYNCHRONIZED"})
        t += M(minutes=5)
    return docs


SOURCE = {"title": "Ops platform metrics",
          "description": "5-minute hypervisor and VM CPU / CPU ready (contention), app response time, and SQL Server log usage, backup age and AG send / redo queues for the ops fleet.",
          "esql": "FROM metrics-ops.platform-*", "tags": ["olly-demo", "metrics"]}


def ensure_source():
    ex = lambda t, p: kb("POST", "/api/agent_builder/tools/_execute", {"tool_id": t, "tool_params": p})["results"][0]
    have = {s["title"] for s in ex("observability.nightshift.source_list", {})["data"]["sources"]}
    print("source exists:" if SOURCE["title"] in have else "source created:", SOURCE["title"])
    if SOURCE["title"] not in have:
        ex("observability.nightshift.source_create", SOURCE)


def main():
    es("DELETE", f"/_data_stream/{PLAT}", ok_404=True)
    es("PUT", "/_index_template/ops-platform-demo", {"index_patterns": [PLAT], "data_stream": {}, "priority": 600, "template": {"mappings": {
        "dynamic_templates": [{"strings_as_keyword": {"match_mapping_type": "string", "unmatch": "message", "mapping": {"type": "keyword", "ignore_above": 1024}}}],
        "properties": {"@timestamp": {"type": "date"}, "data_stream": {"properties": {"type": {"type": "constant_keyword"}, "dataset": {"type": "constant_keyword"},
                                                                                       "namespace": {"type": "constant_keyword"}}}}}}})
    for idx in ("logs-ops.events-demo", "logs-sqlserver.errorlog-demo"):
        es("POST", f"/{idx}/_delete_by_query?conflicts=proceed&refresh=true", {"query": {"terms": {"labels.scenario": SCENS}}})
    es("POST", "/traces-apm-demo/_delete_by_query?conflicts=proceed&refresh=true", {"query": {"terms": {"service.name": ["cart-service", "pricing-service"]}}})

    c.SVC["cart-service"] = ("nodejs", "2.3.1")
    c.SVC["pricing-service"] = ("java", "2.7.4")
    build_jobs()
    build_autogrows()
    uc4_events()
    uc5_events()
    uc5_traces()
    uc6_events()
    mdocs = platform_metrics()
    events = [(s, d) for _, s, d in g.finalize() if d["@timestamp"] <= iso(datetime.now(timezone.utc))]
    cart = [d for d in c.TDOCS if d["service.name"] == "cart-service" and d["processor.event"] == "transaction"]
    bad = sum(1 for d in cart if d["event.outcome"] == "failure")
    print(f"UC4: {len(JOBS)} job windows since {T_RPT:%m-%d %H:%M}Z | UC5: canary since {DEPLOY_P:%m-%d %H:%M}Z, cart error rate {100 * bad / max(1, len(cart)):.1f}% "
          f"({bad}/{len(cart)}) | UC6: backups failing since {T_CHG:%m-%d %H:%M}Z, {len(AUTOGROWS)} log autogrows")
    print(f"docs: metrics {len(mdocs)}, traces {len(c.TDOCS)}, events {len(events)}")
    for stream, docs in ((PLAT, mdocs), (c.TR, c.TDOCS)):
        ok, nbad = bulk([(stream, d) for d in docs])
        print(f"{stream}: indexed {ok}, failed {nbad}")
    ok, nbad = bulk(events)
    print(f"events: indexed {ok}, failed {nbad}")
    ensure_source()


if __name__ == "__main__":
    main()
