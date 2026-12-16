"""Generate operational data for a VMware + Nutanix + AWS fleet and load it.

  python3 02_generate_load.py                  # backfill 24h of history with all scenarios
  python3 02_generate_load.py --replay sql_failover --speed 4
                                               # play one incident live, starting now (fires the alert rules)

Scenarios (history offsets are hours before 'now'):
  patch_window    -20h  planned rolling Linux reboots                 (benign - must NOT alert as unexpected)
  drs_rebalance   -17h  DRS vMotion storm + one manual migration      (benign noise)
  sql_manual_fo   -14h  planned manual AG failover + failback         (benign - must NOT alert as automatic)
  nutanix_node    -11h  AHV node failure -> HA restarts, unclean boots
  aws_mix          -7h  EC2 OOM->panic reboot, system status check auto-recovery, Spot interruption
  sql_failover     -3h  HEADLINE: datastore latency -> ESXi PSOD -> vSphere HA -> WSFC eviction ->
                        automatic AG failover -> unclean SQL node reboot -> resync
"""
import argparse
import bisect
import random
import time
from datetime import datetime, timedelta, timezone
from math import sin, pi

from common import bulk

random.seed(7)
EV, SQL, MET = "logs-ops.events-demo", "logs-sqlserver.errorlog-demo", "metrics-ops.host-demo"
M = lambda **k: timedelta(**k)

# --------------------------------------------------------------------------- fleet
FLEET = {}      # name -> entity dict
MOVES = {}      # vm -> [(ts, host)] placement timeline
DOWN = {}       # name -> [(t0, t1)]
EFFECTS = []    # metric overrides
SQL_ROLES = []  # [(ts, {node: role})]
DOCS = []       # (stream, doc)
SCEN = [None]   # current scenario label (demo ground truth, stored in labels.scenario)


def ent(name, platform, os_, role, cluster, host=None, kind="vm", **kw):
    e = dict(name=name, platform=platform, os=os_, role=role, cluster=cluster, host=host, kind=kind, **kw)
    FLEET[name] = e
    MOVES[name] = [(datetime.min.replace(tzinfo=timezone.utc), host)] if host else []
    return e


ESX = [f"esx-prod-0{i}" for i in range(1, 5)]
NTNX = [f"ntnx-node-0{i}" for i in range(1, 4)]
for h in ESX:
    ent(h, "vmware", "vmware-esxi", "hypervisor", "PROD-CL01", kind="hypervisor", datastore="ds-prod-ssd-01")
for h in NTNX:
    ent(h, "nutanix", "nutanix-ahv", "hypervisor", "NTNX-CL02", kind="hypervisor", datastore="default-container-1")

vm_specs = [("web-prd-01", "web"), ("web-prd-02", "web"), ("web-prd-03", "web"), ("web-prd-04", "web"),
            ("app-prd-01", "app"), ("app-prd-02", "app"), ("app-prd-03", "app"), ("app-prd-04", "app"),
            ("cache-prd-01", "cache"), ("cache-prd-02", "cache"), ("batch-prd-01", "batch")]
for i, (n, role) in enumerate(vm_specs):
    ent(n, "vmware", "linux", role, "PROD-CL01", host=ESX[i % 4])
ent("SQLPRD01", "vmware", "windows", "sql", "PROD-CL01", host="esx-prod-03")
ent("SQLPRD02", "vmware", "windows", "sql", "PROD-CL01", host="esx-prod-01")
for i, role in enumerate(["web", "web", "app", "app", "app", "batch"]):
    ent(f"ntnx-{role}-0{i+1}", "nutanix", "linux", role, "NTNX-CL02", host=NTNX[i % 3])
AZ = ["us-east-1a", "us-east-1b", "us-east-1c"]
for i, (n, role) in enumerate([("aws-web-01", "web"), ("aws-web-02", "web"), ("aws-web-03", "web"), ("aws-api-01", "app"),
                               ("aws-api-02", "app"), ("aws-api-03", "app"), ("aws-worker-01", "batch"), ("aws-worker-02", "batch")]):
    ent(n, "aws", "linux", role, "asg-" + role, kind="ec2", instance_id="i-0%016x" % random.getrandbits(64),
        az=AZ[i % 3], itype="m6i.xlarge" if role != "batch" else "c6i.2xlarge")
MGMT = {"vmware": ent("vc01", "vmware", "vcenter", "mgmt", "PROD-CL01", kind="mgmt"),
        "nutanix": ent("prism-central", "nutanix", "prism", "mgmt", "NTNX-CL02", kind="mgmt"),
        "aws": ent("aws-cloudtrail", "aws", "aws", "mgmt", "us-east-1", kind="mgmt")}
SQL_ROLES.append((datetime.min.replace(tzinfo=timezone.utc), {"SQLPRD01": "PRIMARY", "SQLPRD02": "SECONDARY"}))


def place(vm, ts):
    mv = MOVES[vm]
    i = bisect.bisect_right([m[0] for m in mv], ts) - 1
    return mv[i][1] if i >= 0 else None


def sql_role(node, ts):
    r = [x for x in SQL_ROLES if x[0] <= ts][-1][1]
    return r[node]


def is_down(name, ts):
    return any(a <= ts < b for a, b in DOWN.get(name, []))


def iso(ts):
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (ts.microsecond // 1000)


def base(ts, e):
    d = {"_ts": ts, "host.name": e["name"], "ops.platform": e["platform"], "ops.cluster": e["cluster"],
         "ops.role": e["role"], "host.os.family": e["os"] if e["os"] in ("linux", "windows") else e["os"]}
    if e["kind"] in ("vm", "ec2"):
        d["ops.vm.name"] = e["name"]
    if e["kind"] == "vm":
        d["ops.hypervisor.host"] = place(e["name"], ts)
    if e["platform"] == "aws":
        d.update({"cloud.provider": "aws", "cloud.region": "us-east-1"})
        if e["kind"] == "ec2":
            d.update({"cloud.instance.id": e["instance_id"], "cloud.availability_zone": e["az"],
                      "cloud.machine.type": e["itype"]})
    if SCEN[0]:
        d["labels.scenario"] = SCEN[0]
    return d


def ev(ts, e, action, msg, cat="host", outcome="success", code=None, provider=None, sev="info", sql=False, **extra):
    d = base(ts, e)
    stream = SQL if sql else EV
    d.update({"message": msg, "event.action": action, "event.category": cat, "event.outcome": outcome,
              "log.level": sev, "event.kind": "event",
              "event.dataset": "sqlserver.errorlog" if sql else "ops.events",
              "data_stream.type": "logs", "data_stream.dataset": "sqlserver.errorlog" if sql else "ops.events",
              "data_stream.namespace": "demo"})
    if code:
        d["event.code"] = str(code)
    if provider:
        d["event.provider"] = provider
    d.update(extra)
    DOCS.append((stream, d))


def down(name, t0, t1):
    DOWN.setdefault(name, []).append((t0, t1))


def effect(names, field, t0, t1, fn):
    EFFECTS.append(dict(names=set(names), field=field, t0=t0, t1=t1, fn=fn))


# --------------------------------------------------------------------------- building blocks
def shutdown_clean(e, t, chg, why):
    if e["os"] == "windows":
        ev(t, e, "system-shutdown", f"The process C:\\Windows\\system32\\wuauclt.exe ({e['name']}) has initiated the restart of computer {e['name']} "
           f"on behalf of NT AUTHORITY\\SYSTEM for the following reason: Operating System: Recovery (Planned). Comment: {chg}",
           code=1074, provider="User32", **{"ops.reboot.planned": True, "ops.change.id": chg})
    else:
        ev(t, e, "system-shutdown", f"systemd[1]: Shutting down. ({why}; change {chg})", provider="systemd",
           **{"ops.reboot.planned": True, "ops.change.id": chg})


def boot(e, t, unclean, pre=""):
    prev = "unclean" if unclean else "clean"
    if e["os"] == "windows":
        if unclean:
            ev(t, e, "system-boot", "The previous system shutdown was unexpected.", sev="error",
               code=6008, provider="EventLog", **{"ops.boot.previous_shutdown": prev})
            ev(t, e, "system-boot-kernel-power", "The system has rebooted without cleanly shutting down first. This error could be caused if "
               "the system stopped responding, crashed, or lost power unexpectedly.", sev="critical", code=41,
               provider="Microsoft-Windows-Kernel-Power", **{"ops.boot.previous_shutdown": prev})
        else:
            ev(t, e, "system-boot", "The Event log service was started.", code=6005, provider="EventLog",
               **{"ops.boot.previous_shutdown": prev})
    else:
        if unclean:
            ev(t - M(seconds=3), e, "fs-recovery", "EXT4-fs (sda1): recovering journal", sev="warning", provider="kernel")
        ev(t, e, "system-boot", f"-- Boot {random.getrandbits(32):08x} -- systemd[1]: Reached target Multi-User System.",
           sev="warning" if unclean else "info", provider="systemd", **{"ops.boot.previous_shutdown": prev})


def planned_reboot(e, t, chg, why, dur=95):
    shutdown_clean(e, t, chg, why)
    down(e["name"], t + M(seconds=5), t + M(seconds=dur))
    boot(e, t + M(seconds=dur), False)


def unexpected_reboot(e, t, kind, dur=120):
    n = e["name"]
    pre = {
        "oom": [(-25, "oom-kill", "Out of memory: Killed process 18342 (java) total-vm:9876543kB, anon-rss:7340032kB, shmem-rss:0kB, UID:1001"),
                (-2, "kernel-panic", "Kernel panic - not syncing: Out of memory: system-wide panic_on_oom is enabled")],
        "panic": [(-3, "kernel-oops", "BUG: unable to handle kernel NULL pointer dereference at 0000000000000010"),
                  (-1, "kernel-panic", "Kernel panic - not syncing: Fatal exception in interrupt")],
        "hw": [(-2, "machine-check", "mce: [Hardware Error]: CPU 3: Machine Check: 0 Bank 5: be00000000800400"),
               (-1, "kernel-panic", "Kernel panic - not syncing: Fatal Machine check")],
    }.get(kind, [])
    for off, act, msg in pre:
        ev(t + M(seconds=off), e, act, msg, sev="critical", provider="kernel")
    down(n, t, t + M(seconds=dur))
    boot(e, t + M(seconds=dur), True)
    return t + M(seconds=dur)


def migrate(vm, t, dest, mtype, user=None, scen_note=None):
    e = FLEET[vm]
    src = place(vm, t)
    if src == dest:
        return
    m = MGMT[e["platform"]]
    dur = random.randint(9000, 40000)
    if e["platform"] == "vmware":
        msg = f"Migration of virtual machine {vm} from {src} to {dest} completed" + (f" ({'DRS' if mtype == 'drs' else 'vMotion by ' + user})" )
    else:
        msg = f"VM {vm} live migrated from {src} to {dest} ({'ADS load balancing' if mtype == 'drs' else 'manual by ' + user})"
    extra = {"ops.vm.name": vm, "ops.migration.type": mtype, "ops.migration.source_host": src,
             "ops.migration.dest_host": dest, "ops.migration.duration_ms": dur}
    if user:
        extra["user.name"] = user
    ev(t, m, "vm-migrated", msg, cat="configuration", provider="vpxd" if e["platform"] == "vmware" else "acropolis", **extra)
    MOVES[vm].append((t, dest))


def hypervisor_failure(host, t, victims, dests, back_after_min, texts):
    h = FLEET[host]
    m = MGMT[h["platform"]]
    ev(t, h, "host-panic", texts["panic"], sev="critical", provider="vmkernel" if h["platform"] == "vmware" else "ahv")
    down(host, t, t + M(minutes=back_after_min))
    ev(t + M(seconds=15), m, "host-failure", texts["lost"].format(host=host), cat="host", outcome="failure", sev="critical",
       code=texts.get("code"), provider="vpxd" if h["platform"] == "vmware" else "prism", **{"ops.failed_host": host})
    ev(t + M(seconds=32), m, "host-failure", texts["ha"].format(host=host), cat="host", outcome="failure", sev="critical",
       provider="vpxd" if h["platform"] == "vmware" else "prism", **{"ops.failed_host": host})
    restarts = {}
    for i, v in enumerate(victims):
        tr = t + M(seconds=70 + 11 * i)
        dest = dests[i % len(dests)]
        down(v, t, tr + M(seconds=40))
        ev(tr, m, "vm-ha-restart", texts["restart"].format(vm=v, dest=dest, cluster=h["cluster"]), cat="host", sev="warning",
           provider="vpxd" if h["platform"] == "vmware" else "acropolis",
           **{"ops.vm.name": v, "ops.migration.type": "ha", "ops.migration.source_host": host, "ops.migration.dest_host": dest,
              "ops.failed_host": host})
        MOVES[v].append((tr, dest))
        restarts[v] = tr + M(seconds=40)
        boot(FLEET[v], restarts[v], True)
    tb = t + M(minutes=back_after_min)
    ev(tb, m, "host-connected", f"Host {host} is connected to vCenter / cluster again" , cat="host", provider="vpxd" if h["platform"] == "vmware" else "prism")
    return restarts


def sql_roles_change(t, new_primary):
    old = [n for n, r in SQL_ROLES[-1][1].items() if r == "PRIMARY"][0]
    SQL_ROLES.append((t, {new_primary: "PRIMARY", old: "SECONDARY"} if old != new_primary else SQL_ROLES[-1][1]))
    return old


def ag_msg_1480(db, frm, to, how):
    return (f"The availability group database \"{db}\" is changing roles from \"{frm}\" to \"{to}\" because the mirroring session or "
            f"availability group failed over due to {how}. This is an informational message only. No user action is required.")


def ag_state(t, node, frm, to):
    ev(t, FLEET[node], "ag-replica-state-change",
       f"The state of the local availability replica in availability group 'AG-PROD' has changed from '{frm}' to '{to}'. "
       "The state changed because the availability group is coming online.", code=19406, provider="MSSQLSERVER", sql=True,
       **{"sqlserver.ag.name": "AG-PROD", "sqlserver.ag.replica_state": to})


def ag_failover_events(t, new, old, how, old_alive, chg=None, user=None):
    n, o = FLEET[new], FLEET[old]
    extra = {"sqlserver.ag.name": "AG-PROD", "sqlserver.ag.database": "OrdersDB"}
    if chg:
        extra["ops.change.id"] = chg
    if user:
        extra["user.name"] = user
        ev(t - M(seconds=2), n, "ag-failover-command", f"ALTER AVAILABILITY GROUP [AG-PROD] FAILOVER; executed by {user}",
           provider="MSSQLSERVER", sql=True, code=17137, **extra)
    ag_state(t, new, "SECONDARY_NORMAL", "RESOLVING_NORMAL")
    ev(t + M(seconds=3), n, "ag-role-change", ag_msg_1480("OrdersDB", "SECONDARY", "PRIMARY", how), code=1480, provider="MSSQLSERVER",
       sql=True, **extra)
    ag_state(t + M(seconds=4), new, "RESOLVING_NORMAL", "PRIMARY_NORMAL")
    ev(t + M(seconds=9), n, "ag-listener-online", "The availability group listener 'AG-PROD-LSN' is now online.", code=19456,
       provider="MSSQLSERVER", sql=True, **extra)
    if old_alive:
        ag_state(t + M(seconds=1), old, "PRIMARY_NORMAL", "RESOLVING_NORMAL")
        ev(t + M(seconds=3), o, "ag-role-change", ag_msg_1480("OrdersDB", "PRIMARY", "SECONDARY", how), code=1480,
           provider="MSSQLSERVER", sql=True, **extra)
        ag_state(t + M(seconds=5), old, "RESOLVING_NORMAL", "SECONDARY_NORMAL")
    SQL_ROLES.append((t + M(seconds=4), {new: "PRIMARY", old: "SECONDARY"}))


# --------------------------------------------------------------------------- scenarios
def patch_window(T, lead):
    chg = "CHG0041872"
    for i, n in enumerate(["web-prd-01", "web-prd-02", "app-prd-01", "cache-prd-01", "ntnx-web-01", "aws-web-01"]):
        e = FLEET[n]
        why = "unattended-upgrades: kernel 5.14.0-427 installed, reboot required"
        planned_reboot(e, T + M(minutes=7 * i), chg, why)
    for n in ("aws-web-01",):
        ev(T + M(minutes=30), MGMT["aws"], "ec2-reboot-instances", f"RebootInstances called for {FLEET[n]['instance_id']} by ssm-patch-role",
           cat="configuration", provider="ec2.amazonaws.com", **{"ops.vm.name": n, "ops.change.id": chg})


def drs_rebalance(T, lead):
    vms = [v for v, e in FLEET.items() if e["platform"] == "vmware" and e["kind"] == "vm" and e["role"] != "sql"]
    for i in range(14):
        v = random.choice(vms)
        migrate(v, T + M(seconds=40 * i + random.randint(0, 20)), random.choice(ESX), "drs")
    migrate("batch-prd-01", T + M(minutes=15), "esx-prod-02", "manual", user="jsmith@corp.local")
    for i in range(6):
        migrate(random.choice([v for v, e in FLEET.items() if e["platform"] == "nutanix" and e["kind"] == "vm"]),
                T + M(minutes=2 * i + 1), random.choice(NTNX), "drs")


def sql_manual_fo(T, lead):
    chg = "CHG0041903"
    ag_failover_events(T, "SQLPRD02", "SQLPRD01", "manual failover", True, chg=chg, user="CORP\\svc_dba")
    ev(T + M(seconds=20), FLEET["SQLPRD02"], "ag-sync", "AlwaysOn Availability Groups data movement for database 'OrdersDB' has been resumed.",
       code=35265, provider="MSSQLSERVER", sql=True, **{"sqlserver.ag.name": "AG-PROD"})
    T2 = T + M(minutes=25)
    ag_failover_events(T2, "SQLPRD01", "SQLPRD02", "manual failover", True, chg=chg, user="CORP\\svc_dba")


def nutanix_node(T, lead):
    victims = [v for v, e in FLEET.items() if e["platform"] == "nutanix" and e["kind"] == "vm" and place(v, T) == "ntnx-node-02"]
    texts = {"panic": "AHV kernel: hardware watchdog: BUG: soft lockup - CPU#12 stuck for 22s! Kernel panic - not syncing: softlockup: hung tasks",
             "lost": "Alert A130342: Node {host} (AHV) is down - the host is unreachable from the Controller VMs.",
             "ha": "Acropolis HA: host {host} declared failed; restarting its VMs on healthy hosts in the cluster.",
             "restart": "Acropolis HA restarted VM {vm} on host {dest}", "code": "A130342"}
    hypervisor_failure("ntnx-node-02", T, victims, ["ntnx-node-01", "ntnx-node-03"], 18, texts)
    effect(["ntnx-node-01", "ntnx-node-03"], "system.cpu.total.pct", T + M(seconds=60), T + M(minutes=20), lambda p, v: v + 25)


def aws_mix(T, lead):
    mg = MGMT["aws"]
    # 1. OOM -> panic_on_oom reboot
    e = FLEET["aws-api-02"]
    effect([e["name"]], "system.memory.used.pct", T - M(minutes=20), T, lambda p, v: 60 + 38 * p)
    unexpected_reboot(e, T, "oom", 105)
    # 2. system status check failure -> auto-recovery (underlying host hardware)
    e = FLEET["aws-web-03"]
    t = T + M(minutes=40)
    ev(t, mg, "ec2-status-check-failed", f"CloudWatch alarm: StatusCheckFailed_System for {e['instance_id']} (aws-web-03) is ALARM - "
       "instance status checks failed: the underlying host is impaired.", outcome="failure", sev="critical", provider="cloudwatch",
       **{"ops.vm.name": e["name"]})
    ev(t + M(seconds=62), mg, "ec2-auto-recovery", f"EC2 auto-recovery initiated for {e['instance_id']} ({e['name']}); instance will be migrated to new underlying hardware.",
       sev="warning", provider="ec2.amazonaws.com", **{"ops.vm.name": e["name"]})
    down(e["name"], t, t + M(seconds=215))
    boot(e, t + M(seconds=215), True)
    # 3. Spot interruption on batch worker
    e = FLEET["aws-worker-02"]
    t = T + M(minutes=75)
    ev(t, mg, "spot-interruption-warning", f"EC2 Spot Instance interruption notice: {e['instance_id']} will be terminated in 2 minutes (capacity reclaimed).",
       sev="warning", provider="ec2.amazonaws.com", **{"ops.vm.name": e["name"]})
    ev(t + M(minutes=2), mg, "instance-terminated", f"Instance {e['instance_id']} terminated by Spot service", provider="ec2.amazonaws.com",
       **{"ops.vm.name": e["name"]})
    down(e["name"], t + M(minutes=2), t + M(minutes=4, seconds=30))
    ev(t + M(minutes=4), mg, "instance-launched", "AutoScaling: launched replacement instance for aws-worker-02 (asg-batch)", provider="autoscaling.amazonaws.com",
       **{"ops.vm.name": e["name"]})
    ev(t + M(minutes=4, seconds=30), e, "system-boot", "cloud-init: first boot of new instance", provider="cloud-init",
       **{"ops.boot.previous_shutdown": "new-instance"})


def sql_failover(T, lead):
    """T = moment esx-prod-03 crashes. Precursor (storage latency) starts at T-lead."""
    sql1, sql2 = FLEET["SQLPRD01"], FLEET["SQLPRD02"]
    t0 = T - M(seconds=lead)
    # --- precursor: datastore latency climbs, SQL sees I/O stalls
    ramp = lambda p: min(1.0, p * 3)
    effect(ESX, "ops.datastore.latency_ms", t0, T + M(minutes=12), lambda p, v: v + 210 * ramp(p))
    effect(["SQLPRD01"], "system.diskio.latency_ms", t0, T, lambda p, v: v + 190 * ramp(p))
    effect(["SQLPRD01"], "ops.sql.io_stall_ms", t0, T, lambda p, v: v + 4200 * ramp(p))
    effect(["SQLPRD01"], "ops.sql.batch_requests_per_sec", t0, T, lambda p, v: v * (1 - 0.6 * ramp(p)))
    effect(["esx-prod-03"], "system.cpu.total.pct", t0, T, lambda p, v: v + 30 * ramp(p))
    for i in range(6):
        ts = t0 + M(seconds=lead * (0.15 + 0.14 * i))
        lat = int(14000 + 35000 * i * 1.5 + random.randint(0, 9000))
        ev(ts, FLEET["esx-prod-03"], "storage-latency-warning",
           f"Device naa.600a098038314c5a2b3f4d4c2f6e5a45 performance has deteriorated. I/O latency increased from average value of 3123 microseconds to {lat} microseconds.",
           sev="warning", provider="vmkernel", **{"ops.datastore.name": "ds-prod-ssd-01"})
        ev(ts + M(seconds=2), sql1, "sql-slow-io",
           f"SQL Server has encountered {12 + 9*i} occurrence(s) of I/O requests taking longer than 15 seconds to complete on file [G:\\SQLData\\OrdersDB.mdf] in database [OrdersDB] (5). "
           f"The OS file handle is 0x00000000000009C4. The offset of the latest long I/O is: 0x000000a3b00000",
           code=833, sev="warning", provider="MSSQLSERVER", sql=True, **{"sqlserver.ag.name": "AG-PROD"})
        if i >= 3:
            ev(ts + M(seconds=5), sql2, "ag-lease-warning", "Availability group lease timeout approaching: no lease renewal received from the primary replica in 14000 ms.",
               code=19421, sev="warning", provider="MSSQLSERVER", sql=True, **{"sqlserver.ag.name": "AG-PROD"})
    # --- the crash
    victims = [v for v, e in FLEET.items() if e["platform"] == "vmware" and e["kind"] == "vm" and place(v, T) == "esx-prod-03"]
    texts = {"panic": "@BlueScreen: #PF Exception 14 in world 2102394:vmm0:SQLPRD01 IP 0x41802c4a5b2e addr 0x430154a2f000 -- VMware ESXi [PANIC] PSOD",
             "lost": "Host {host}.corp.local is not responding (HostConnectionLostEvent).",
             "ha": "vSphere HA detected that host {host} failed (HostCrashedEvent)",
             "restart": "vSphere HA restarted virtual machine {vm} on host {dest} in cluster {cluster}", "code": "HostConnectionLostEvent"}
    restarts = hypervisor_failure("esx-prod-03", T, victims, ["esx-prod-01", "esx-prod-02", "esx-prod-04"], 22, texts)
    effect([v for v in victims if FLEET[v]["role"] == "app"] + ["app-prd-01", "app-prd-02", "app-prd-03", "app-prd-04"],
           "ops.app.http_5xx_per_min", T + M(seconds=5), T + M(seconds=110), lambda p, v: v + 140 * (1 - p * 0.5))
    effect(["app-prd-01", "app-prd-02", "app-prd-03", "app-prd-04"], "ops.app.response_ms", T + M(seconds=5), T + M(seconds=140), lambda p, v: v * 6)
    # --- WSFC reacts on the surviving node
    ev(T + M(seconds=8), sql2, "wsfc-node-removed", "Cluster node 'SQLPRD01' was removed from the active failover cluster membership. The Cluster service on this node may have stopped. "
       "This could also be due to the node having lost communication with other active nodes in the failover cluster.", code=1135, sev="critical",
       provider="Microsoft-Windows-FailoverClustering", sql=True, **{"ops.wsfc.cluster": "WSFC-SQLPRD", "ops.wsfc.node": "SQLPRD01"})
    ev(T + M(seconds=9), sql2, "wsfc-resource-failed", "Cluster resource 'AG-PROD' of type 'SQL Server Availability Group' in clustered role 'AG-PROD' failed.", code=1069,
       sev="error", provider="Microsoft-Windows-FailoverClustering", sql=True, **{"ops.wsfc.cluster": "WSFC-SQLPRD"})
    ag_failover_events(T + M(seconds=14), "SQLPRD02", "SQLPRD01", "automatic failover", old_alive=False)
    ev(T + M(seconds=15), sql2, "ag-sync", "A connection timeout has occurred on a previously established connection to availability replica 'SQLPRD01' with id [B8E1...]. "
       "Either a networking or firewall issue exists, or the availability replica has transitioned to the resolving role.", code=35206, sev="warning",
       provider="MSSQLSERVER", sql=True, **{"sqlserver.ag.name": "AG-PROD"})
    # --- SQLPRD01 restarted by HA elsewhere, rejoins as secondary
    tr = restarts["SQLPRD01"]
    tj = tr + M(seconds=95)
    ev(tj, sql2, "wsfc-node-joined", "Cluster node 'SQLPRD01' joined the failover cluster.", code=1136, provider="Microsoft-Windows-FailoverClustering", sql=True,
       **{"ops.wsfc.cluster": "WSFC-SQLPRD", "ops.wsfc.node": "SQLPRD01"})
    ev(tj + M(seconds=12), sql1, "ag-role-change", ag_msg_1480("OrdersDB", "RESOLVING", "SECONDARY", "automatic failover"), code=1480, provider="MSSQLSERVER", sql=True,
       **{"sqlserver.ag.name": "AG-PROD", "sqlserver.ag.database": "OrdersDB"})
    ev(tj + M(seconds=14), sql1, "ag-sync", "AlwaysOn Availability Groups data movement for database 'OrdersDB' has been suspended for the following reason: \"system\" (Source ID 1; Source string: 'SUSPEND_FROM_PARTNER').",
       code=35264, sev="warning", provider="MSSQLSERVER", sql=True, **{"sqlserver.ag.name": "AG-PROD"})
    ev(tj + M(seconds=60), sql1, "ag-sync", "AlwaysOn Availability Groups data movement for database 'OrdersDB' has been resumed.", code=35265,
       provider="MSSQLSERVER", sql=True, **{"sqlserver.ag.name": "AG-PROD"})
    ev(tj + M(minutes=5), sql1, "ag-synchronized", "Availability replica 'SQLPRD01' is SYNCHRONIZED for database 'OrdersDB'.", code=35267,
       provider="MSSQLSERVER", sql=True, **{"sqlserver.ag.name": "AG-PROD"})
    effect(["SQLPRD01"], "ops.sql.ag.sync_state", tj, tj + M(minutes=5), lambda p, v: "NOT_SYNCHRONIZING" if p < 0.2 else "SYNCHRONIZING")
    effect(["SQLPRD01", "SQLPRD02"], "ops.sql.batch_requests_per_sec", T + M(seconds=14), T + M(seconds=60), lambda p, v: v * 0.2)
    # --- recovery: DRS rebalances after host returns
    for i, v in enumerate(["app-prd-02", "web-prd-03", "cache-prd-02"]):
        migrate(v, T + M(minutes=26 + 2 * i), "esx-prod-03", "drs")


SCENARIOS = {  # name -> (offset hours before now, fn, lead seconds for history, tail minutes)
    "patch_window": (20, patch_window, 0, 45),
    "drs_rebalance": (17, drs_rebalance, 0, 25),
    "sql_manual_fo": (14, sql_manual_fo, 0, 40),
    "nutanix_node": (11, nutanix_node, 0, 30),
    "aws_mix": (7, aws_mix, 1200, 85),
    "sql_failover": (3, sql_failover, 1500, 50),
}


# --------------------------------------------------------------------------- baseline metrics
def diurnal(ts):
    return 0.75 + 0.25 * sin((ts.hour + ts.minute / 60 - 8) / 24 * 2 * pi * 1.0)


PROFILE = {"web": 28, "app": 38, "sql": 32, "cache": 14, "batch": 22, "hypervisor": 48}


def metric_docs(start, end, step=120):
    t = start
    while t <= end:
        for n, e in FLEET.items():
            if e["kind"] == "mgmt" or is_down(n, t):
                continue
            ts = t + M(seconds=random.randint(0, 20))
            d = base(ts, e)
            d.pop("labels.scenario", None)
            k = diurnal(ts)
            cpu = max(1, random.gauss(PROFILE[e["role"]] * k, 3))
            vals = {"system.cpu.total.pct": cpu,
                    "system.memory.used.pct": random.gauss(62 if e["kind"] == "hypervisor" else 55, 2.5),
                    "system.network.in.bytes": max(0, random.gauss(2.5e6 * k, 4e5))}
            if e["kind"] == "hypervisor":
                vals["ops.datastore.name"] = e["datastore"]
                vals["ops.datastore.latency_ms"] = max(0.5, random.gauss(3.2, 0.5))
                vals["ops.vm.count"] = float(sum(1 for v in FLEET if FLEET[v]["kind"] == "vm" and place(v, ts) == n and not is_down(v, ts)))
            else:
                vals["system.diskio.latency_ms"] = max(0.3, random.gauss(2.0, 0.4))
            if e["role"] in ("web", "app"):
                vals["ops.app.http_5xx_per_min"] = max(0, random.gauss(1.2, 0.8))
                vals["ops.app.response_ms"] = max(20, random.gauss(120 if e["role"] == "app" else 80, 12))
            if e["role"] == "sql":
                vals["ops.sql.batch_requests_per_sec"] = max(10, random.gauss(1800 * k, 120))
                vals["ops.sql.io_stall_ms"] = max(0, random.gauss(40, 12))
                vals["ops.sql.ag.role"] = sql_role(n, ts)
                vals["ops.sql.ag.sync_state"] = "SYNCHRONIZED"
            for ef in EFFECTS:
                if n in ef["names"] and ef["field"] in vals and ef["t0"] <= ts < ef["t1"]:
                    p = (ts - ef["t0"]) / (ef["t1"] - ef["t0"])
                    vals[ef["field"]] = ef["fn"](p, vals[ef["field"]])
            for kk, vv in list(vals.items()):
                vals[kk] = round(float(vv), 2) if not isinstance(vv, str) else vv
            for pct in ("system.cpu.total.pct", "system.memory.used.pct"):
                vals[pct] = min(vals[pct], 100.0)
            d.update(vals)
            d.update({"data_stream.type": "metrics", "data_stream.dataset": "ops.host", "data_stream.namespace": "demo",
                      "event.dataset": "ops.host"})
            DOCS.append((MET, d))
        t += M(seconds=step)


# --------------------------------------------------------------------------- main
def finalize(shift=None):
    out = []
    for stream, d in DOCS:
        d = dict(d)
        ts = d.pop("_ts")
        if shift:
            ts = shift(ts)
        d["@timestamp"] = iso(ts)
        out.append((ts, stream, d))
    out.sort(key=lambda x: x[0])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--replay", choices=list(SCENARIOS), help="play one scenario in (compressed) real time starting now")
    ap.add_argument("--speed", type=float, default=4.0, help="replay time compression")
    ap.add_argument("--lead", type=int, default=600, help="replay: seconds of precursor before the main event")
    a = ap.parse_args()
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)

    if a.replay:
        off, fn, _, tail = SCENARIOS[a.replay]
        lead = a.lead if fn in (sql_failover, aws_mix) else 0
        T = now + M(seconds=lead)
        SCEN[0] = a.replay
        fn(T, lead)
        SCEN[0] = None
        w0, w1 = now, T + M(minutes=tail)
        metric_docs(w0, w1)
        anchor = datetime.now(timezone.utc)
        out = finalize(lambda ts: anchor + (ts - w0) / a.speed)
        print(f"replaying '{a.replay}': {len(out)} docs, ~{(w1 - w0).total_seconds() / a.speed / 60:.1f} min; main event in ~{lead / a.speed / 60:.1f} min")
        i = 0
        while i < len(out):
            nowt = datetime.now(timezone.utc)
            batch = []
            while i < len(out) and out[i][0] <= nowt:
                batch.append((out[i][1], out[i][2]))
                i += 1
            if batch:
                bulk(batch)
            time.sleep(1)
        print("replay finished")
        return

    start = now - M(hours=a.hours)
    for name, (off, fn, lead, tail) in SCENARIOS.items():
        if off > a.hours:
            continue
        SCEN[0] = name
        fn(now - M(hours=off), lead)
    SCEN[0] = None
    metric_docs(start, now)
    out = finalize()
    out = [x for x in out if x[0] <= datetime.now(timezone.utc)]
    n_ev = sum(1 for _, s, _ in out if s == EV)
    n_sql = sum(1 for _, s, _ in out if s == SQL)
    n_m = sum(1 for _, s, _ in out if s == MET)
    print(f"generated {len(out)} docs: {n_ev} ops events, {n_sql} sql/wsfc events, {n_m} metric docs; loading...")
    ok, bad = bulk([(s, d) for _, s, d in out])
    print(f"indexed {ok}, failed {bad}")


if __name__ == "__main__":
    main()
