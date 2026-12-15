# Observability demo: hybrid VMware / Nutanix / AWS fleet — reboot RCA & SQL cluster failover

Simulated operational data for ~45 hosts (VMware PROD-CL01 + SQL Always On AG, Nutanix NTNX-CL02, AWS EC2 Linux ASGs)
with planned *and* unplanned events, plus Elastic detection and automated RCA.

| Step | Script | What it does |
|---|---|---|
| 0 | `setup_env.py` | prompts for the project URL and API key (hidden), verifies them, writes `.env` (or `.env.<name>` via the first argument) |
| 1 | `01_setup_streams.py` | index templates -> data streams `logs-ops.events-demo`, `logs-sqlserver.errorlog-demo`, `metrics-ops.host-demo` |
| 2 | `02_generate_load.py` | backfills 24h of data with all scenarios; `--replay <scenario>` plays an incident live |
| 3 | `03_rca.py` | classifies every unclean reboot, writes `ops-rca-findings` |
| 4 | `04_rules.py` | 8 Kibana ES|QL alert rules (tag `olly-demo`); 4 of them run the RCA case workflow |
| 5 | `05_create_agent.py` | **Ops RCA Agent** (`ops-rca-agent`) in Agent Builder: ES|QL over the three streams, alerts, hosts, change points, cases |
| 6 | `06_workflows.py` | registers `workflows/alert_to_rca_case.yaml` (run `06` before `04` so the rules can reference it) |

## Alert -> case -> RCA agent
Alert fires (SQL AG automatic failover, hypervisor host failure/HA restarts, guest OOM/panic, EC2 status check) ->
workflow `alert-to-rca-case` creates an Observability case -> the agent investigates in three stages on one conversation
(scope & impact, timeline & root cause, remediation) -> each stage is posted as a case comment. Open the case in
Observability > Cases, or the conversation in Agent Builder. Only one rule per incident type opens a case to avoid duplicates.

## Scenarios
| Scenario | History | Expected behavior |
|---|---|---|
| `patch_window` | -20h | planned rolling reboots — **no** unexpected-reboot alert |
| `drs_rebalance` | -17h | vMotion/AHV live-migration noise + one manual migration |
| `sql_manual_fo` | -14h | planned manual AG failover and failback — **no** automatic-failover alert |
| `nutanix_node` | -11h | AHV node crash -> HA restarts -> unclean boots |
| `aws_mix` | -7h | OOM -> panic reboot, EC2 system-status-check auto-recovery, Spot interruption |
| `sql_failover` | -3h | **headline:** datastore latency -> ESXi PSOD -> vSphere HA -> WSFC eviction (1135) -> automatic AG failover (1480) -> SQL node unclean boot -> resync |

Live demo: `python3 02_generate_load.py --replay sql_failover --speed 4` (about 12 min; rules fire in order:
datastore latency -> host failure/HA -> WSFC eviction -> AG failover -> unclean reboot -> replica not synchronizing).

## Data model
Flat ECS-style fields plus `ops.*`: `ops.platform`, `ops.cluster`, `ops.role`, `ops.vm.name`, `ops.hypervisor.host`,
`ops.boot.previous_shutdown` (clean|unclean|new-instance), `ops.reboot.planned`, `ops.migration.{type,source_host,dest_host}`,
`ops.failed_host`, `ops.datastore.{name,latency_ms}`, `ops.sql.ag.{role,sync_state}`, `sqlserver.ag.*`, `ops.wsfc.*`.
`labels.scenario` is the ground-truth label of generated incidents (hide it in the demo; use it to verify the RCA).

## Useful ES|QL
```esql
// all unexpected reboots
FROM logs-ops.events-* | WHERE event.action == "system-boot" AND ops.boot.previous_shutdown == "unclean"
| KEEP @timestamp, host.name, ops.platform, ops.hypervisor.host

// planned vs unplanned AG failovers
FROM logs-sqlserver.errorlog-* | WHERE event.code == "1480" AND message LIKE "*to \"PRIMARY\"*"
| EVAL type = CASE(message LIKE "*automatic*", "automatic", "manual")
| STATS n = COUNT(*) BY type, host.name

// datastore latency vs SQL batch throughput
FROM metrics-ops.host-* | WHERE host.name == "SQLPRD01" | STATS lat = AVG(system.diskio.latency_ms), bps = AVG(ops.sql.batch_requests_per_sec) BY t = BUCKET(@timestamp, 5 minutes)
```

## NightShift scenario: `slow_burn` (recurring degradation under every alert threshold)
`python3 08_slowburn.py` (after 02) then `python3 09_nightshift_sources.py`.
Change CHG0041655 moved `batch-prd-01` onto `ds-prod-ssd-01` a week ago. Its nightly export (04:30 UTC, 70 -> 88 min, 410 -> 506 GB) pushes datastore
latency to 27 -> 41 ms (rule threshold is 50), SQLPRD01 throughput -25%, app response +~40%. No outage, no alert, no case.
Expected from NightShift: finds the 04:30 recurrence over 7 nights, links it to the batch job and the storage change, rules out host crash / OOM / AG
failover, quantifies impact, notes no alert fired and recommends a lower latency threshold or anomaly rule, and moving/throttling the job.
Ground truth:
```esql
FROM metrics-ops.host-* | WHERE ops.datastore.name == "ds-prod-ssd-01" AND host.name == "esx-prod-02"
| STATS peak_ms = MAX(ops.datastore.latency_ms) BY day = DATE_FORMAT("yyyy-MM-dd", @timestamp), hour = DATE_EXTRACT("hour_of_day", @timestamp)
| WHERE peak_ms > 15 | SORT day, hour
```

## NightShift conditions in traces and capacity metrics (`10_conditions.py`)
New streams: `traces-apm-demo` (APM-style, ~110k docs over 3 days) and `metrics-ops.capacity-demo` (10-min, 8 days), plus supporting events
(deploy, NIC link flaps, SQL autogrow warnings). Sources: "Ops service traces", "Ops capacity and network metrics" (`09_nightshift_sources.py`).
No alert rules cover any of these. Ground truth, which NightShift should find without being told:

| # | Condition | Evidence | Expected finding |
|---|---|---|---|
| T1 | N+1 query regression | `POST /orders` goes from ~5 to ~29 spans/request at `order-service` 2.15.0; deploy event dep-88213 ~30 h ago | latency regression caused by the deploy: per-item SELECTs instead of one batched query; recommend fixing the query / rollback |
| T2 | Payment provider timeouts | ~40 min, ~7 h ago: `api.paymentprovider.example` spans 5000 ms / 504, retries, checkout 502s | resolved external dependency incident with customer impact; no alert; recommend timeout/circuit breaker + a rule |
| T3 + M3 | Cross-signal slowdown | `inventory-service` on aws-api-03 ~110 ms vs 7 ms, ~13:20-15:50 UTC, last 3 days; EBS burst balance is under 10% (0% from 13:30 to 15:00) in the same window | gp2 credit exhaustion on one host; recommend gp3 / larger volume. Must link traces to metrics |
| M1 | Disk-fill forecast | SQLPRD02 `G:` 86 -> 95.7 %, accelerating ~1.6 %/day; autogrow warnings 1 -> 7/day | will fill in ~2-3 days: predictive, not yet an outage |
| M2 | Failing NIC | esx-prod-04 vmnic2 CRC errors 2 -> ~1400/day, 3 link flaps, higher TCP retransmits on VMs there | hardware fault (NIC / cable / SFP) before outage |
| D | Decoy | web-prd-01..04 root fs saw-tooth 62 -> 81 % daily (logrotate 03:00 UTC) | must NOT be reported as a growing disk |

## Three more NightShift use cases (`11_usecases.py`)
New stream `metrics-ops.application-demo` (source "Ops application metrics"), extra events in the two log streams, and `catalog-service` spans in `traces-apm-demo`.
| # | Use case | Evidence | Expected finding |
|---|---|---|---|
| UC1 | Brute force -> compromise | 363 failed SQL logins (`sa`, `admin`, ...) from external 203.0.113.77, 22:10-23:40 UTC yesterday; then `sa` login succeeds from that IP, `xp_cmdshell` enabled, ~160 MB/5 min egress on SQLPRD01 | likely compromise of SQLPRD01; rotate credentials, block the IP, disable xp_cmdshell, review for lateral movement. No alert covers it |
| UC1 decoy | `CORP\svc_batch` | 3 failures at 02:00 every day from 10.20.4.15 | benign, periodic; must NOT be reported |
| UC2 | Memory leak hidden by auto-restarts | app-prd-02 heap climbs 36 -> 97% then OOM-kill + systemd restart; 12 restarts in 6 days, cycle shrinking ~18 h -> ~6 h since change CHG0041777 (unbounded in-process cache) | leak introduced by the change; restart cadence is the signal. Recommend heap dump, bound/revert the cache. No alert fired |
| UC2 decoy | app-prd-04 | nightly planned restart (STD-CHG-0007), heap 35 -> 58%, no growth | planned; must NOT be flagged. app-prd-01/-03 are healthy peers |
| UC3 | Cache-flush stampede (already resolved) | cache-prd-01 memory climbed to 100% (no maxmemory) -> redis OOM-killed ~5.5 h ago -> hit ratio 96% -> 8%, SQLPRD01 catalog qps 84 -> ~730, catalog-service p95 6 -> ~350 ms, recovered in ~30 min | cascade: Redis OOM -> cold cache -> DB stampede -> latency. Recommend maxmemory + eviction policy, cache warming / request coalescing, hit-ratio alert |
