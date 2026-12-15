"""Three more NightShift use cases (logs+network, metrics+logs, events+traces+metrics), each with a decoy.

  UC1 brute-force -> compromise   SQLPRD01 error log: ~360 failed logins ('sa', 'admin', ...) from ONE external IP over 90 min yesterday night,
                                  then a successful 'sa' login from that IP, xp_cmdshell enabled, and an egress spike. No alert covers it.
                                  Decoy: CORP\\svc_batch fails 3 logins every day at 02:00 from an internal host (benign, periodic).
  UC2 leak hidden by restarts     app-prd-02 (order-service) JVM heap climbs 36% -> 97% then is OOM-killed and auto-restarted by systemd. Since change
                                  CHG0041777 (6 days ago) the cycle shrinks 20 h -> ~5 h. Heap never alerts; the restart cadence is the signal.
                                  Decoy: app-prd-04 is restarted nightly by a standing change and its heap saw-tooths 35 -> 58 % (planned, no growth).
  UC3 cache-flush stampede        ~5.5 h ago redis on cache-prd-01 is OOM-killed (its memory climbed to 100 % over days: no maxmemory), cache goes cold,
                                  hit ratio 96 % -> 8 %, SQLPRD01 catalog queries x6, catalog-service p95 goes ~6 ms -> ~350 ms (no errors), self-recovers in ~30 min.

New data: stream metrics-ops.application-demo; extra events in the two log streams; catalog-service spans in traces-apm-demo.
Run after 02 and 10.  Idempotent.     python3 11_usecases.py
"""
import importlib
import math
import random
from datetime import datetime, timedelta, timezone

from common import es, bulk

c = importlib.import_module("10_conditions")      # trace helpers + templates
g = c.g
M, iso, hx, now = g.M, g.iso, c.hx, c.now
random.seed(41)
APPM = "metrics-ops.application-demo"
SCENS = ["uc_bruteforce", "uc_leak", "uc_stampede"]
DAYS = 7
START = now - M(days=DAYS)


# --------------------------------------------------------------------------- UC1: brute force -> compromise (SQL error log)
def uc1_bruteforce():
    g.SCEN[0] = "uc_bruteforce"
    sql1 = g.FLEET["SQLPRD01"]
    ip = "203.0.113.77"                                           # TEST-NET-3 documentation address
    t0 = (now - M(days=1)).replace(hour=22, minute=10)
    users = ["sa", "sa", "sa", "admin", "sqladmin", "sysadmin", "dba", "svc_sql", "backup", "test"]
    n, t = 0, t0
    while t < t0 + M(minutes=90):
        u = random.choice(users)
        g.ev(t, sql1, "login-failed", f"Login failed for user '{u}'. Reason: Password did not match that for the login provided. [CLIENT: {ip}]",
             code=18456, outcome="failure", sev="error", provider="MSSQLSERVER", sql=True,
             **{"user.name": u, "source.ip": ip, "event.category": "authentication"})
        n += 1
        t += M(seconds=random.uniform(8, 22))
    tw = t0 + M(minutes=91)
    g.ev(tw, sql1, "login-succeeded", f"Login succeeded for user 'sa'. Connection made using SQL Server Authentication. [CLIENT: {ip}]",
         code=18454, outcome="success", provider="MSSQLSERVER", sql=True, **{"user.name": "sa", "source.ip": ip, "event.category": "authentication"})
    g.ev(tw + M(seconds=95), sql1, "config-change", "Configuration option 'show advanced options' changed from 0 to 1. Run the RECONFIGURE statement to install.",
         code=15457, provider="MSSQLSERVER", sql=True, **{"user.name": "sa", "source.ip": ip, "event.category": "configuration"})
    g.ev(tw + M(seconds=118), sql1, "config-change", "Configuration option 'xp_cmdshell' changed from 0 to 1. Run the RECONFIGURE statement to install.",
         code=15457, sev="warning", provider="MSSQLSERVER", sql=True, **{"user.name": "sa", "source.ip": ip, "event.category": "configuration"})
    # background noise + decoy (benign periodic failure at 02:00 from an internal host, every day)
    g.SCEN[0] = "uc_bruteforce"
    for d in range(DAYS + 1):
        day = (START + M(days=d)).replace(hour=2, minute=0, second=5)
        for k in range(3):
            if day + M(seconds=40 * k) <= now:
                g.ev(day + M(seconds=40 * k), sql1, "login-failed", "Login failed for user 'CORP\\svc_batch'. Reason: The account is locked out / password rotation pending. [CLIENT: 10.20.4.15]",
                     code=18456, outcome="failure", sev="error", provider="MSSQLSERVER", sql=True,
                     **{"user.name": "CORP\\svc_batch", "source.ip": "10.20.4.15", "event.category": "authentication"})
        for _ in range(random.randint(0, 2)):                     # the odd typo
            tt = START + M(days=d, minutes=random.randint(480, 1000))
            if tt <= now:
                u = random.choice(["CORP\\jdoe", "CORP\\asmith", "CORP\\mlee"])
                g.ev(tt, sql1, "login-failed", f"Login failed for user '{u}'. Reason: Password did not match that for the login provided. [CLIENT: 10.20.7.{random.randint(10, 60)}]",
                     code=18456, outcome="failure", sev="error", provider="MSSQLSERVER", sql=True,
                     **{"user.name": u, "source.ip": "10.20.7.30", "event.category": "authentication"})
    g.SCEN[0] = None
    return t0, tw, n


# --------------------------------------------------------------------------- UC2: leak masked by restarts
CYCLES = []         # app-prd-02 restart times
LEAK_START = now - M(days=6)


def build_cycles():
    t, L = LEAK_START, 20.0
    while True:
        t = t + M(hours=L)
        if t > now:
            break
        CYCLES.append(t)
        L *= 0.9


def heap02(ts):
    prev = LEAK_START
    for r in CYCLES:
        if r <= ts:
            prev = r
    nxt = next((r for r in CYCLES if r > ts), None)
    if nxt is None:   # current cycle: assume the next cycle length continues the trend
        last_len = (CYCLES[-1] - (CYCLES[-2] if len(CYCLES) > 1 else LEAK_START)).total_seconds() / 3600 * 0.9
        frac = (ts - prev).total_seconds() / 3600 / last_len
    else:
        frac = (ts - prev).total_seconds() / (nxt - prev).total_seconds()
    return 36 + 61 * min(frac, 1.0)


def uc2_events():
    g.SCEN[0] = "uc_leak"
    e = g.FLEET["app-prd-02"]
    g.ev(LEAK_START, e, "config-change", "order-service config updated: product.cache.enabled=true, product.cache.max-entries=unlimited (CHG0041777: enable in-process product cache)",
         cat="configuration", provider="config-agent", **{"ops.change.id": "CHG0041777", "ops.service.name": "order-service", "user.name": "svc_change@corp.local"})
    for i, r in enumerate(CYCLES, 1):
        g.ev(r - M(seconds=14), e, "oom-kill", "java.lang.OutOfMemoryError: Java heap space - order-service (pid 2214) heap 4096M/4096M, GC overhead limit exceeded",
             sev="critical", provider="order-service", **{"ops.service.name": "order-service"})
        g.ev(r - M(seconds=3), e, "service-restart", "systemd[1]: order-service.service: Main process exited, code=killed, status=9/KILL", sev="warning", provider="systemd",
             **{"ops.service.name": "order-service"})
        g.ev(r + M(seconds=6), e, "service-restart", f"systemd[1]: order-service.service: Scheduled restart job, restart counter is at {i}. Started order-service.",
             provider="systemd", **{"ops.service.name": "order-service"})
    # decoy: app-prd-04 restarted nightly by a standing change
    d4 = g.FLEET["app-prd-04"]
    for d in range(DAYS + 1):
        tt = (START + M(days=d)).replace(hour=3, minute=0, second=0)
        if tt <= now:
            g.ev(tt, d4, "service-restart", "systemd[1]: Stopping order-service.service (scheduled restart, standing change STD-CHG-0007)", provider="systemd",
                 **{"ops.service.name": "order-service", "ops.reboot.planned": True, "ops.change.id": "STD-CHG-0007"})
    g.SCEN[0] = None


# --------------------------------------------------------------------------- UC3: cache-flush stampede
T_STAMP = now - M(hours=5, minutes=30)


def hit_ratio(ts):
    if ts < T_STAMP:
        return 0.96
    return 0.96 - 0.88 * math.exp(-(ts - T_STAMP).total_seconds() / 60 / 8)


def cache_mem(ts):
    if ts < T_STAMP:
        return 62 + 38 * (ts - START).total_seconds() / (T_STAMP - START).total_seconds()
    m = (ts - T_STAMP).total_seconds() / 60
    return min(62, 6 + 56 * (1 - math.exp(-m / 12)))


def uc3_events():
    g.SCEN[0] = "uc_stampede"
    e = g.FLEET["cache-prd-01"]
    g.ev(T_STAMP - M(seconds=9), e, "oom-kill", "Out of memory: Killed process 1182 (redis-server) total-vm:17820404kB, anon-rss:16411208kB, UID:996", sev="critical", provider="kernel",
         **{"ops.service.name": "redis"})
    g.ev(T_STAMP, e, "service-restart", "systemd[1]: redis-server.service: Main process exited, code=killed, status=9/KILL", sev="warning", provider="systemd", **{"ops.service.name": "redis"})
    g.ev(T_STAMP + M(seconds=6), e, "service-restart", "systemd[1]: redis-server.service: Scheduled restart job, restart counter is at 1.", provider="systemd", **{"ops.service.name": "redis"})
    g.ev(T_STAMP + M(seconds=9), e, "service-start", "redis-server[3310]: Redis 7.2.4 started. maxmemory not set. DB loaded from disk: 0 keys (cold cache)", sev="warning", provider="redis",
         **{"ops.service.name": "redis"})
    g.SCEN[0] = None


def catalog_trace(t0):
    tid, host = hx(32), random.choice(["app-prd-01", "app-prd-02", "app-prd-03", "app-prd-04"])
    tx = hx(16)
    ms = lambda x: M(microseconds=int(x * 1000))
    hit = random.random() < hit_ratio(t0)
    cur, nsp = 0.0, 0
    d = random.uniform(0.8, 2.2)
    c.span(t0 + ms(1), "catalog-service", host, tid, tx, tx, "GET catalog:{id}", "cache", "redis", d, "redis:cache-prd-01")
    c.TDOCS[-1]["labels.cache_hit"] = hit
    cur += d; nsp += 1
    outcome, status = "success", 200
    if not hit:
        miss = 1 - hit_ratio(t0)
        db = random.uniform(10, 18) * (1 + 30 * max(0.0, (miss - 0.04)) / 0.92) * random.uniform(0.85, 1.25)   # contention under stampede
        c.span(t0 + ms(1 + cur), "catalog-service", host, tid, tx, tx, "SELECT * FROM dbo.Catalog WHERE ItemId = @p0", "db", "mssql", db, "mssql:AG-PROD-LSN")
        cur += db; nsp += 1
        if db > 150 and random.random() < 0.18:
            outcome, status = "failure", 503
        else:
            s = random.uniform(0.8, 2)
            c.span(t0 + ms(1 + cur), "catalog-service", host, tid, tx, tx, "SET catalog:{id}", "cache", "redis", s, "redis:cache-prd-01")
            cur += s; nsp += 1
    c.tx(t0, "catalog-service", host, tid, None, tx, "GET /catalog/{id}", cur + 4, outcome, status, nsp)


def uc3_traces():
    t = c.TRACE_START
    while t <= now:
        k = 0.7 + 0.6 * math.sin((t.hour + t.minute / 60 - 8) / 24 * 2 * math.pi) ** 2
        for _ in range(int(1.5 * k) + (random.random() < (1.5 * k) % 1)):
            catalog_trace(t + M(seconds=random.uniform(0, 59)))
        t += M(minutes=1)


# --------------------------------------------------------------------------- application metrics
def app_metrics(t0_brute, tw):
    docs = []
    stamp = {"data_stream.type": "metrics", "data_stream.dataset": "ops.application", "data_stream.namespace": "demo", "event.dataset": "ops.application"}

    def md(ts, name, **f):
        d = g.base(ts, g.FLEET[name]); d.pop("labels.scenario", None)
        d["@timestamp"] = iso(d.pop("_ts")); d.update(stamp); d.update({k: round(v, 3) if isinstance(v, float) else v for k, v in f.items()})
        docs.append(d)

    t = START
    while t <= now:
        ts = t + M(seconds=random.randint(0, 30))
        k = 0.75 + 0.25 * math.sin((ts.hour + ts.minute / 60 - 8) / 24 * 2 * math.pi)
        for n in ("app-prd-01", "app-prd-02", "app-prd-03", "app-prd-04"):
            if n == "app-prd-02" and ts >= LEAK_START:
                heap = heap02(ts) + random.gauss(0, 0.6)
            elif n == "app-prd-02":
                heap = 45 + 8 * math.sin(ts.timestamp() / 5400) + random.gauss(0, 1)
            elif n == "app-prd-04":        # decoy: nightly planned restart, tiny daily growth
                frac = (((ts.hour * 60 + ts.minute) - 180) % 1440) / 1440
                heap = 35 + 23 * frac + random.gauss(0, 0.6)
            else:                           # healthy GC saw-tooth, no trend
                heap = 48 + 9 * math.sin(ts.timestamp() / 2400 + hash(n) % 7) + random.gauss(0, 1.2)
            heap = max(20.0, min(heap, 99.5))
            gc = 18 + max(0.0, heap - 60) * 3.5 * (1 + 0.1 * random.random()) + random.gauss(0, 2)
            md(ts, n, **{"service.name": "order-service", "ops.jvm.heap.used.pct": heap, "ops.jvm.gc.pause_ms": max(5.0, gc)})
        for n in ("cache-prd-01", "cache-prd-02"):
            if n == "cache-prd-01":
                mem, hr = cache_mem(ts), hit_ratio(ts) + random.gauss(0, 0.004)
            else:
                mem, hr = 58 + random.gauss(0, 0.8), 0.96 + random.gauss(0, 0.004)
            md(ts, n, **{"ops.cache.used_memory.pct": max(1.0, min(mem + random.gauss(0, 0.3), 100.0)), "ops.cache.hit_ratio": max(0.0, min(hr, 1.0)),
                         "ops.cache.maxmemory_set": False})
        miss = 1 - hit_ratio(ts)
        qps = 120 * k * (1 + 5.5 * max(0.0, miss - 0.04) / 0.92) + random.gauss(0, 6)
        egress = 2.0e6 * k + random.gauss(0, 2e5)
        if tw + M(minutes=8) <= ts < tw + M(minutes=48):
            egress += 1.4e8 * random.uniform(0.8, 1.2)                    # exfil-sized outbound transfer after the xp_cmdshell change
        md(ts, "SQLPRD01", **{"ops.db.catalog_queries_per_sec": max(5.0, qps), "ops.net.egress.bytes": max(0.0, egress)})
        t += M(minutes=5)
    return docs


def main():
    for ds in (APPM,):
        es("DELETE", f"/_data_stream/{ds}", ok_404=True)
    es("PUT", "/_index_template/ops-application-demo", {"index_patterns": [APPM], "data_stream": {}, "priority": 600, "template": {"mappings": {
        "dynamic_templates": [{"strings_as_keyword": {"match_mapping_type": "string", "unmatch": "message", "mapping": {"type": "keyword", "ignore_above": 1024}}}],
        "properties": {"@timestamp": {"type": "date"}, "data_stream": {"properties": {"type": {"type": "constant_keyword"}, "dataset": {"type": "constant_keyword"},
                                                                                       "namespace": {"type": "constant_keyword"}}}}}}})
    for idx in ("logs-ops.events-demo", "logs-sqlserver.errorlog-demo"):
        es("POST", f"/{idx}/_delete_by_query?conflicts=proceed&refresh=true", {"query": {"terms": {"labels.scenario": SCENS}}})
    es("POST", "/traces-apm-demo/_delete_by_query?conflicts=proceed&refresh=true", {"query": {"term": {"service.name": "catalog-service"}}})

    c.SVC["catalog-service"] = ("java", "3.2.1")
    build_cycles()
    t0, tw, n_fail = uc1_bruteforce()
    uc2_events()
    uc3_events()
    uc3_traces()
    mdocs = app_metrics(t0, tw)
    events = [(s, d) for _, s, d in g.finalize() if d["@timestamp"] <= iso(datetime.now(timezone.utc))]
    print(f"UC1: {n_fail} failed logins {t0:%m-%d %H:%M}Z, success {tw:%H:%M}Z | UC2: {len(CYCLES)} restarts: "
          + ", ".join(f"{r:%m-%d %H:%M}" for r in CYCLES[:3]) + " ... " + f"{CYCLES[-1]:%m-%d %H:%M}" + f" | UC3: stampede at {T_STAMP:%m-%d %H:%M}Z")
    print(f"docs: metrics {len(mdocs)}, catalog traces {len(c.TDOCS)}, events {len(events)}")
    for stream, docs in ((APPM, mdocs), (c.TR, c.TDOCS)):
        ok, bad = bulk([(stream, d) for d in docs])
        print(f"{stream}: indexed {ok}, failed {bad}")
    ok, bad = bulk(events)
    print(f"events: indexed {ok}, failed {bad}")


if __name__ == "__main__":
    main()
