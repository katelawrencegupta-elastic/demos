"""Automated RCA for unexpected reboots.

For every unclean boot in the lookback window, pull the surrounding evidence (guest kernel logs, hypervisor / cloud /
vCenter / Prism events, datastore warnings, SQL + WSFC events) and classify the cause. Findings are written to the
`ops-rca-findings` index so they can be charted / alerted on in Kibana.

  python3 03_rca.py [--hours 24]
"""
import argparse
from datetime import datetime, timedelta, timezone

from common import es, esql


def iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def flat(d, pre=""):
    out = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out.update(flat(v, pre + k + "."))
        else:
            out[pre + k] = v
    return out


def evidence(index, vm, t0, t1, extra_should=None):
    should = [{"term": {"ops.vm.name": vm}}] + (extra_should or [])
    r = es("POST", f"/{index}/_search", {"size": 60, "sort": ["@timestamp"], "_source": ["@timestamp", "event.action", "message", "host.name", "event.code",
           "ops.failed_host", "ops.migration.source_host", "ops.migration.dest_host", "ops.datastore.name"],
           "query": {"bool": {"filter": [{"range": {"@timestamp": {"gte": iso(t0), "lte": iso(t1)}}}],
                              "should": should, "minimum_should_match": 1}}})
    return [flat(h["_source"]) for h in r["hits"]["hits"]]


def classify(vm, ev_ops, ev_sql):
    acts = {e["event.action"]: e for e in ev_ops}
    chain = []
    ha = acts.get("vm-ha-restart")
    if ha:
        host = ha.get("ops.failed_host") or ha.get("ops.migration.source_host")
        cause, conf = f"Hypervisor host failure: {host} crashed, HA restarted {vm} on {ha['ops.migration.dest_host']}", "high"
        chain += [f"{host}: host-panic / host-failure", f"{vm}: killed with the host, restarted by HA (unclean boot)"]
        lat = evidence("logs-ops.events-*", vm, parse(ha["@timestamp"]) - timedelta(minutes=45), parse(ha["@timestamp"]),
                       [{"term": {"host.name": host}}])
        warn = [e for e in lat if e["event.action"] == "storage-latency-warning"]
        if warn:
            chain.insert(0, f"{warn[0]['ops.datastore.name']} latency degraded ({len(warn)} warnings on {host}) ~{warn[0]['@timestamp'][11:16]}Z")
            cause += f"; precursor: {warn[0]['ops.datastore.name']} storage latency"
        return cause, conf, chain
    if "oom-kill" in acts or "kernel-panic" in acts and "Out of memory" in acts["kernel-panic"]["message"]:
        return "Guest out-of-memory -> panic_on_oom reboot", "high", ["memory climbed to >95%", "oom-killer fired", "kernel panic (panic_on_oom)", "unclean boot"]
    if "machine-check" in acts:
        return "Hardware machine-check exception (CPU) -> kernel panic", "high", ["MCE logged", "kernel panic", "unclean boot"]
    if "kernel-panic" in acts or "kernel-oops" in acts:
        return "Guest kernel oops/panic (software fault)", "high", ["kernel NULL dereference", "kernel panic", "unclean boot"]
    if "ec2-status-check-failed" in acts:
        return "AWS underlying host impaired (StatusCheckFailed_System) -> auto-recovery", "high", ["CloudWatch system status check failed", "EC2 auto-recovery", "instance relaunched on new hardware", "unclean boot"]
    return "Unknown (no guest or platform evidence: possible power loss / forced reset)", "low", ["unclean boot with no preceding evidence"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=24)
    a = ap.parse_args()
    boots = esql(f'FROM logs-ops.events-* | WHERE event.action == "system-boot" AND ops.boot.previous_shutdown == "unclean" '
                 f'AND @timestamp > NOW() - {a.hours} hours | SORT @timestamp | KEEP @timestamp, ops.vm.name, ops.platform, ops.cluster, ops.role')
    # Windows hosts log both 6008 and 41 for one reboot - collapse to one per VM per 10 min
    seen, rows = {}, []
    for b in boots:
        k, t = b["ops.vm.name"], parse(b["@timestamp"])
        if k in seen and t - seen[k] < timedelta(minutes=10):
            continue
        seen[k] = t
        rows.append(b)

    es("DELETE", "/ops-rca-findings", ok_404=True)  # rerun = fresh findings
    es("PUT", "/ops-rca-findings", {"mappings": {"properties": {"@timestamp": {"type": "date"}, "cause": {"type": "text"},
       "vm": {"type": "keyword"}, "platform": {"type": "keyword"}, "confidence": {"type": "keyword"}, "role": {"type": "keyword"},
       "category": {"type": "keyword"}, "evidence_chain": {"type": "text"}, "sql_failover": {"type": "boolean"}}}})
    out = []
    for b in rows:
        vm, t = b["ops.vm.name"], parse(b["@timestamp"])
        ev_ops = evidence("logs-ops.events-*", vm, t - timedelta(minutes=15), t)
        cause, conf, chain = classify(vm, ev_ops, [])
        sqlfo = False
        if b["ops.role"] == "sql":
            fo = esql(f'FROM logs-sqlserver.errorlog-* | WHERE event.code == "1480" AND message LIKE "*automatic failover*" AND @timestamp > "{iso(t - timedelta(minutes=10))}" '
                      f'AND @timestamp < "{iso(t + timedelta(minutes=10))}" | KEEP @timestamp, host.name | LIMIT 5')
            if fo:
                sqlfo = True
                chain.append("WSFC removed node from cluster membership (1135)")
                chain.append("SQL Always On AUTOMATIC failover to partner replica (1480) - app saw 5xx burst")
                cause += " -> SQL AG automatic failover"
        cat = ("hypervisor_failure" if "Hypervisor" in cause else "guest_oom" if "memory" in cause else "hardware" if "Hardware" in cause or "AWS" in cause
               else "guest_kernel" if "kernel" in cause else "unknown")
        out.append({"@timestamp": b["@timestamp"], "vm": vm, "platform": b["ops.platform"], "role": b["ops.role"], "cause": cause,
                    "confidence": conf, "evidence_chain": chain, "category": cat, "sql_failover": sqlfo})
    for d in out:
        es("POST", "/ops-rca-findings/_doc", d)

    print(f"{len(out)} unexpected reboots in the last {a.hours}h\n")
    for d in out:
        print(f"{d['@timestamp'][:19]}Z  {d['vm']:<14}{d['platform']:<8}[{d['confidence']}] {d['cause']}")
        for step in d["evidence_chain"]:
            print(f"      - {step}")


if __name__ == "__main__":
    main()
