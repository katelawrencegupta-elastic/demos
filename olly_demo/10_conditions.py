"""Additional telemetry for NightShift: an APM-style traces stream and a capacity/network metrics stream, with hidden conditions.

New data streams (templates created here):  traces-apm-demo   metrics-ops.capacity-demo     (+ a few supporting log events)

Planted conditions (ground truth; see README):
  T1  N+1 query regression      order-service 2.15.0 (deploy ~30h ago): POST /orders goes from 1 batched SQL span to 18-32 per-item SELECTs
  T2  External dependency       api.paymentprovider.example times out (5 s) for 40 min ~7h ago; retries; checkout 502s; self-resolved, no alert
  T3  Cross-signal slowdown     inventory-service on aws-api-03 is 8x slower ~13:20-15:50 UTC on each of the last 3 days = its gp2 EBS volume out of burst credits (balance < 10%)
  M1  Disk-fill forecast        SQLPRD02 G: used 86% -> ~95.6% over 8 days, accelerating (~1.6 %/day now, full in ~2.7 days); autogrow warnings increasing
  M2  Failing NIC               esx-prod-04 vmnic2 CRC errors / drops growing exponentially since ~day 3.5, link flaps, TCP retransmits up on its VMs
  M3  EBS credit exhaustion     aws-api-03 burst balance hits 0 daily (the cause of T3)
  D   Decoy (must NOT be flagged) web-prd-01..04 root fs saw-tooth 62% -> 81% -> 62% (daily logrotate at 03:00 UTC)

Idempotent (drops and recreates its own streams).     python3 10_conditions.py
"""
import importlib
import math
import random
from datetime import datetime, timedelta, timezone

from common import es, bulk

g = importlib.import_module("02_generate_load")
M = g.M
random.seed(23)
TR, CAP = "traces-apm-demo", "metrics-ops.capacity-demo"
now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
DAYS = 8
START = now - M(days=DAYS)
TRACE_START = now - M(days=3)
DEPLOY = now - M(hours=30)
PAY0, PAY1 = now - M(hours=7), now - M(hours=7) + M(minutes=40)
hx = lambda n: "%0*x" % (n, random.getrandbits(n * 4))
iso = g.iso


# --------------------------------------------------------------------------- templates
def templates():
    dyn = [{"strings_as_keyword": {"match_mapping_type": "string", "unmatch": "message", "mapping": {"type": "keyword", "ignore_above": 1024}}}]
    ds = {"properties": {"type": {"type": "constant_keyword"}, "dataset": {"type": "constant_keyword"}, "namespace": {"type": "constant_keyword"}}}
    es("PUT", "/_index_template/ops-traces-apm-demo", {
        "index_patterns": ["traces-apm-demo"], "data_stream": {}, "priority": 600,
        "template": {"mappings": {"dynamic_templates": dyn, "properties": {
            "@timestamp": {"type": "date"}, "timestamp": {"properties": {"us": {"type": "long"}}}, "data_stream": ds,
            "transaction": {"properties": {"duration": {"properties": {"us": {"type": "long"}}}, "sampled": {"type": "boolean"},
                                           "span_count": {"properties": {"started": {"type": "long"}}}}},
            "span": {"properties": {"duration": {"properties": {"us": {"type": "long"}}}}},
            "http": {"properties": {"response": {"properties": {"status_code": {"type": "long"}}}}}}}}})
    es("PUT", "/_index_template/ops-capacity-demo", {
        "index_patterns": ["metrics-ops.capacity-demo"], "data_stream": {}, "priority": 600,
        "template": {"mappings": {"dynamic_templates": dyn, "properties": {"@timestamp": {"type": "date"}, "data_stream": ds}}}})


# --------------------------------------------------------------------------- traces
SVC = {"web-frontend": ("nodejs", "1.9.4"), "order-service": ("java", None), "inventory-service": ("java", "1.7.0")}
WEB = ["web-prd-01", "web-prd-02", "web-prd-03", "aws-web-01", "aws-web-02"]
APP = ["app-prd-01", "app-prd-02", "app-prd-03", "app-prd-04"]
INV = ["aws-api-01", "aws-api-02", "aws-api-03"]
TDOCS = []


def ebs_low(ts):
    """aws-api-03 gp2 volume is effectively out of credits (balance < 10%, affected days only) - same curve as ebs_balance()."""
    return ts.date() >= (now - M(days=2)).date() and ebs_balance(ts) < 10


def tdoc(ts, svc, host, **f):
    agent, ver = SVC[svc]
    if svc == "order-service":
        ver = "2.15.0" if ts >= DEPLOY else "2.14.2"
    d = {"@timestamp": iso(ts), "timestamp.us": int(ts.timestamp() * 1e6), "service.name": svc, "service.version": ver,
         "service.environment": "production", "service.node.name": host, "host.name": host, "agent.name": agent,
         "data_stream.type": "traces", "data_stream.dataset": "apm", "data_stream.namespace": "demo", "event.dataset": "apm"}
    d.update(f)
    TDOCS.append(d)


def span(ts, svc, host, tid, parent, txid, name, typ, sub, dur_ms, dest=None, outcome="success", status=None):
    f = {"processor.event": "span", "trace.id": tid, "parent.id": parent, "transaction.id": txid, "span.id": hx(16), "span.name": name,
         "span.type": typ, "span.subtype": sub, "span.duration.us": int(dur_ms * 1000), "event.outcome": outcome}
    if dest:
        f["span.destination.service.resource"] = dest
    if status:
        f["http.response.status_code"] = status
    tdoc(ts, svc, host, **f)
    return f["span.id"]


def tx(ts, svc, host, tid, parent, txid, name, dur_ms, outcome="success", status=200, nspans=0):
    f = {"processor.event": "transaction", "trace.id": tid, "transaction.id": txid, "transaction.name": name, "transaction.type": "request",
         "transaction.duration.us": int(dur_ms * 1000), "transaction.sampled": True, "transaction.result": f"HTTP {status // 100}xx",
         "transaction.span_count.started": nspans, "event.outcome": outcome, "http.response.status_code": status}
    if parent:
        f["parent.id"] = parent
    tdoc(ts, svc, host, **f)


def checkout(t0):
    tid, web, app = hx(32), random.choice(WEB), random.choice(APP)
    ftx, otx, itx = hx(16), hx(16), hx(16)
    ms = lambda x: M(microseconds=int(x * 1000))
    n_new = t0 >= DEPLOY
    # ---- order-service transaction body (offsets in ms from order start)
    cur, nsp = 0.0, 0
    cur_ts = lambda: t0 + ms(5 + cur)
    d = random.uniform(1, 3); span(cur_ts(), "order-service", app, tid, otx, otx, "GET session", "cache", "redis", d, "redis"); cur += d; nsp += 1
    if n_new:   # N+1: one SELECT per cart item
        for _ in range(random.randint(18, 32)):
            d = random.uniform(3, 9); span(cur_ts(), "order-service", app, tid, otx, otx, "SELECT * FROM dbo.Products WHERE ProductId = @p0", "db", "mssql", d, "mssql:AG-PROD-LSN"); cur += d; nsp += 1
    else:
        d = random.uniform(12, 20); span(cur_ts(), "order-service", app, tid, otx, otx, "SELECT * FROM dbo.Products WHERE ProductId IN (@p0, @p1, @p2)", "db", "mssql", d, "mssql:AG-PROD-LSN"); cur += d; nsp += 1
    # inventory-service (cross-service; slow on aws-api-03 when its EBS credits are gone)
    ihost = random.choice(INV)
    slow = ihost == "aws-api-03" and ebs_low(t0)
    qd = random.uniform(70, 150) if slow else random.uniform(4, 9)
    itx_dur = qd + random.uniform(8, 16)
    ispan_start = cur_ts()
    sid = span(ispan_start, "order-service", app, tid, otx, otx, "GET inventory-service/stock", "external", "http", itx_dur + 4, "inventory-service:8080"); nsp += 1
    ts_i = ispan_start + ms(2)
    span(ts_i + ms(3), "inventory-service", ihost, tid, itx, itx, "SELECT qty FROM stock WHERE sku = $1", "db", "postgresql", qd, "postgresql:local")
    tx(ts_i, "inventory-service", ihost, tid, sid, itx, "GET /stock/{sku}", itx_dur, nspans=1)
    cur += itx_dur + 4
    # payments (external dependency): incident window = timeouts + retry
    failed = False
    attempts = 1
    bad = PAY0 <= t0 < PAY1 and random.random() < 0.6
    while True:
        if bad:
            d, out, st = 5000.0, "failure", 504
        else:
            d, out, st = random.uniform(180, 320), "success", 200
        span(cur_ts(), "order-service", app, tid, otx, otx, "POST api.paymentprovider.example/v1/charge", "external", "http", d,
             "api.paymentprovider.example:443", out, st); cur += d; nsp += 1
        if out == "success":
            break
        if attempts == 2:
            failed = True
            break
        attempts += 1
        bad = random.random() < 0.65
    if not failed:
        d = random.uniform(8, 15); span(cur_ts(), "order-service", app, tid, otx, otx, "INSERT INTO dbo.Orders", "db", "mssql", d, "mssql:AG-PROD-LSN"); cur += d; nsp += 1
    odur = cur + 4
    ost, ostat = ("failure", 502) if failed else ("success", 200)
    fs = span(t0 + ms(2), "web-frontend", web, tid, ftx, ftx, "POST order-service/orders", "external", "http", odur + 8, "order-service:8443", ost, ostat)
    tx(t0 + ms(5), "order-service", app, tid, fs, otx, "POST /orders", odur, ost, ostat, nsp)
    tx(t0, "web-frontend", web, tid, None, ftx, "POST /checkout", odur + 16, ost, ostat, 1)


def browse(t0):
    tid, web = hx(32), random.choice(WEB)
    ftx = hx(16)
    d1, d2 = random.uniform(1, 3), random.uniform(6, 14)
    span(t0 + M(milliseconds=1), "web-frontend", web, tid, ftx, ftx, "GET product:{id}", "cache", "redis", d1, "redis")
    span(t0 + M(milliseconds=5), "web-frontend", web, tid, ftx, ftx, "SELECT * FROM dbo.Products WHERE ProductId = @p0", "db", "mssql", d2, "mssql:AG-PROD-LSN")
    tx(t0, "web-frontend", web, tid, None, ftx, "GET /products/{id}", d1 + d2 + 8, nspans=2)


def traces():
    t = TRACE_START
    while t <= now:
        k = 0.7 + 0.6 * math.sin((t.hour + t.minute / 60 - 8) / 24 * 2 * math.pi) ** 2   # busier in the day
        for _ in range(int(1.2 * k) + (random.random() < (1.2 * k) % 1)):
            checkout(t + M(seconds=random.uniform(0, 59)))
        if random.random() < 0.5 * k:
            browse(t + M(seconds=random.uniform(0, 59)))
        t += M(minutes=1)


# --------------------------------------------------------------------------- capacity metrics
def nic_rate(d):          # days since START
    return 0.3 * math.exp((d - 3.5) * 0.9) if d > 3.5 else 0.0


def ebs_balance(ts):
    h = ts.hour + ts.minute / 60
    if ts.date() < (now - M(days=2)).date():
        return min(100.0, 100 - 30 * math.exp(-((h - 13) ** 2) / 4) + random.gauss(0, 1))   # healthy: small dip, never near 0
    if h < 11.5:
        return min(100.0, 80 + 2 * h)
    if h < 13.5:
        return max(0.0, 100 * (1 - (h - 11.5) / 2))
    if h < 15:
        return 0.0
    if h < 20:
        return 60 * (h - 15) / 5
    return 60 + 5 * (h - 20)


def capacity():
    vms = [e for e in g.FLEET.values() if e["kind"] in ("vm", "ec2")]
    basepct = {e["name"]: random.uniform(34, 58) for e in vms}
    VOLUME_ID = {e["name"]: "vol-0" + hx(16) for e in vms if e["kind"] == "ec2"}   # one stable volume per instance
    t = START
    while t <= now:
        ts = t + M(seconds=random.randint(0, 40))
        d = (ts - START).total_seconds() / 86400
        stamp = {"data_stream.type": "metrics", "data_stream.dataset": "ops.capacity", "data_stream.namespace": "demo", "event.dataset": "ops.capacity"}
        for e in vms:
            doc = g.base(ts, e); doc.pop("labels.scenario", None)
            n = e["name"]
            if n == "SQLPRD02":
                pct = 86 + 0.8 * d + 0.05 * d * d + random.gauss(0, 0.05)
            elif n in ("web-prd-01", "web-prd-02", "web-prd-03", "web-prd-04"):
                frac = (((ts.hour * 60 + ts.minute) - 180) % 1440) / 1440
                pct = 62 + 19 * frac + random.gauss(0, 0.2)                       # decoy saw-tooth
            else:
                pct = basepct[n] + 0.02 * d + random.gauss(0, 0.15)
            retr = max(0.0, random.gauss(0.2, 0.05))
            if doc.get("ops.hypervisor.host") == "esx-prod-04" and d > 3.5:
                retr += min(2.0, 0.09 * nic_rate(d)) + random.gauss(0, 0.05)
            doc.update({"system.filesystem.mount_point": "G:\\" if e["os"] == "windows" else "/", "system.filesystem.used.pct": round(min(pct, 99.9), 2),
                        "ops.net.tcp_retransmit.pct": round(max(retr, 0), 2), **stamp})
            TDOCS_CAP.append(doc)
            if e["kind"] == "ec2":
                bal = ebs_balance(ts) if n == "aws-api-03" else min(100.0, 97 + random.gauss(0, 1.2))
                bal = max(0.0, bal)
                TDOCS_CAP.append({**g.base(ts, e), "aws.ebs.volume_id": VOLUME_ID[n], "aws.ebs.volume_type": "gp2",
                                  "aws.ebs.burst_balance.pct": round(bal, 1), "aws.ebs.volume_queue_length": round(random.uniform(6, 11) if bal < 1 else random.uniform(0.1, 0.6), 2),
                                  "aws.ebs.volume_read_ops": round(max(50, random.gauss(180 if bal > 1 else 90, 20))), **stamp})
        for h in g.ESX:
            for nic in ("vmnic1", "vmnic2"):
                bad = h == "esx-prod-04" and nic == "vmnic2"
                f = nic_rate(d) if bad else 0.0
                crc = max(0, round(random.gauss(f, math.sqrt(f) if f else 0))) if bad and f else (1 if random.random() < 0.01 else 0)
                doc = g.base(ts, g.FLEET[h]); doc.pop("labels.scenario", None)
                doc.update({"system.network.name": nic, "ops.net.rx_crc_errors": float(crc), "ops.net.rx_dropped": float(crc * random.randint(2, 4)),
                            "ops.net.link_state": "up", "system.network.in.bytes": round(max(0, random.gauss(6e8, 5e7))), **stamp})
                TDOCS_CAP.append(doc)
        t += M(minutes=10)


TDOCS_CAP = []


# --------------------------------------------------------------------------- supporting log events
def events():
    g.SCEN[0] = "telemetry_conditions"
    cicd = g.ent("ci-cd", "aws", "ci", "mgmt", "prod-pipeline", kind="mgmt")
    g.ev(DEPLOY, cicd, "deployment", "Deployment complete: order-service 2.15.0 (previous 2.14.2) rolled out to production, 4/4 pods healthy",
         cat="configuration", provider="github-actions",
         **{"ops.service.name": "order-service", "ops.deploy.version": "2.15.0", "ops.deploy.previous_version": "2.14.2", "ops.deploy.id": "dep-88213",
            "user.name": "github-actions"})
    for hrs in (20, 9, 3):      # NIC link flaps on esx-prod-04
        tf = now - M(hours=hrs)
        g.ev(tf, g.FLEET["esx-prod-04"], "nic-link-state-change", "Uplink: vmnic2 link state down", sev="warning", provider="vmkernel", **{"ops.net.nic": "vmnic2"})
        g.ev(tf + M(seconds=41), g.FLEET["esx-prod-04"], "nic-link-state-change", "Uplink: vmnic2 link state up (10000 Mbps full duplex)", provider="vmkernel", **{"ops.net.nic": "vmnic2"})
    per_day = [1, 1, 2, 2, 3, 4, 5, 7]                       # SQL log autogrow warnings on SQLPRD02, increasing
    for i, n in enumerate(per_day):
        for _ in range(n):
            tt = START + M(days=i, minutes=random.randint(0, 1439))
            if tt <= now:
                g.ev(tt, g.FLEET["SQLPRD02"], "sql-autogrow", f"Autogrow of file 'OrdersDB_log' in database 'OrdersDB' took {random.randint(900, 900 + 400 * (i + 1))} milliseconds. "
                     "Consider using ALTER DATABASE to set a smaller FILEGROWTH for this file.", code=5144, sev="warning", provider="MSSQLSERVER", sql=True,
                     **{"sqlserver.ag.name": "AG-PROD"})
    g.SCEN[0] = None


def main():
    for ds in (TR, CAP):
        es("DELETE", f"/_data_stream/{ds}", ok_404=True)
    for idx in ("logs-ops.events-demo", "logs-sqlserver.errorlog-demo"):
        es("POST", f"/{idx}/_delete_by_query?conflicts=proceed&refresh=true", {"query": {"term": {"labels.scenario": "telemetry_conditions"}}})
    templates()
    traces()
    capacity()
    events()
    ev = [(s, d) for _, s, d in g.finalize() if d["@timestamp"] <= iso(datetime.now(timezone.utc))]
    n_tr = len(TDOCS)
    print(f"traces: {n_tr} docs, capacity metrics: {len(TDOCS_CAP)} docs, events: {len(ev)}")
    for d in TDOCS_CAP:
        d["@timestamp"] = iso(d.pop("_ts"))
    for stream, docs in ((TR, TDOCS), (CAP, TDOCS_CAP)):
        ok, bad = bulk([(stream, d) for d in docs])
        print(f"{stream}: indexed {ok}, failed {bad}")
    ok, bad = bulk(ev)
    print(f"events: indexed {ok}, failed {bad}")


if __name__ == "__main__":
    main()
